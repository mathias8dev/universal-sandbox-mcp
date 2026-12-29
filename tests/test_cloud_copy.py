import hashlib
from contextlib import closing, contextmanager
from io import BytesIO
import sqlite3
import threading
import time
from pathlib import Path

import asyncio

import httpx
import pytest
from mcp_storage import Missing, RangeFingerprint, RangeSource, Storage, UploadPolicy

from gateway.cloud_copy import CloudCopies, CopyMode, CopyState, RunnerFiles, SourceChanged


class WorkspaceFixture:
    def __init__(self, path: Path):
        self.path = path
        self.release = threading.Event()
        self.release.set()
        self.inject_truncation = False
        self.describe_calls = 0

    def version(self, _):
        from gateway.cloud_copy import SourceVersion

        data = self.path.read_bytes()
        self.describe_calls += 1
        return SourceVersion(hashlib.sha256(data).hexdigest(), len(data))

    def blocks(self, path, version):
        assert self.release.wait(timeout=5)
        data = self.path.read_bytes()
        if hashlib.sha256(data).hexdigest() != version.etag:
            raise SourceChanged("The workspace file has changed")
        yield data[:1] if self.inject_truncation else data


    def access(self, source: RangeSource):
        fixture = self

        class Access:
            def fingerprint(self, block_size):
                data = fixture.path.read_bytes()
                self.verify()
                return RangeFingerprint(
                    hashlib.sha256(data).hexdigest(),
                    tuple(
                        hashlib.sha256(data[i : i + block_size]).hexdigest()
                        for i in range(0, len(data), block_size)
                    ),
                )

            @contextmanager
            def open(self, offset, length):
                self.verify()
                data = fixture.path.read_bytes()[offset : offset + length]
                with BytesIO(data[:1] if fixture.inject_truncation else data) as stream:
                    yield stream

            def verify(self):
                assert fixture.release.wait(timeout=5)
                if hashlib.sha256(fixture.path.read_bytes()).hexdigest() != source.revision:
                    raise SourceChanged("The workspace file has changed")

        return Access()


def done(copies, path):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        job = copies.status(path).copy
        if job is not None and job.state in {CopyState.COPIED, CopyState.FAILED}:
            return job
        time.sleep(0.01)
    pytest.fail("Cloud copy did not finish")


def test_copy_is_durable_repeatable_and_keeps_source(tmp_path):
    source = tmp_path / "movie.wav"
    source.write_bytes(b"first revision")
    runner = WorkspaceFixture(source)
    storage = Storage(tmp_path / "catalog", namespace="test")
    copies = CloudCopies(tmp_path / "catalog", storage, runner)
    name = "session/movie.wav"
    runner.release.clear()
    with copies.worker():
        assert copies.submit(name).copy.state in {CopyState.QUEUED, CopyState.COPYING}
        copies.submit(name)
        assert runner.describe_calls == 2  # A repeated request must revalidate the source.
        runner.release.set()
        receipt = done(copies, name)
        assert receipt.state == CopyState.COPIED
        assert receipt.sha256 == hashlib.sha256(b"first revision").hexdigest()
        assert storage.read(name) == source.read_bytes() == b"first revision"

        copies.submit(name)
        assert done(copies, name).state == CopyState.COPIED
        source.write_bytes(b"second revision")
        copies.submit(name)
        failure = done(copies, name)
        assert failure.state == CopyState.FAILED and "already exists" in failure.error
        assert storage.read(name) == b"first revision"
        assert source.read_bytes() == b"second revision"
    storage.close()


def test_restart_retries_only_the_saved_version_and_incomplete_reads_never_publish(tmp_path):
    source = tmp_path / "draft"
    source.write_bytes(b"draft")
    runner = WorkspaceFixture(source)
    storage = Storage(tmp_path / "catalog", namespace="test")
    copies = CloudCopies(tmp_path / "catalog", storage, runner)
    copies.submit("draft")
    assert copies._claim()["state"] == CopyState.COPYING  # Simulate the worker dying after claim.
    source.write_bytes(b"another draft")
    restarted = CloudCopies(tmp_path / "catalog", storage, runner)
    with restarted.worker():
        failure = done(restarted, "draft")
        assert failure.state == CopyState.FAILED and "changed" in failure.error
        with pytest.raises(Missing):
            storage.stat("draft")
        runner.inject_truncation = True
        restarted.submit("draft")
        assert done(restarted, "draft").state == CopyState.FAILED
        with pytest.raises(Missing):
            storage.stat("draft")
        runner.inject_truncation = False
        restarted.submit("draft")
        assert done(restarted, "draft").state == CopyState.COPIED
        assert storage.read("draft") == b"another draft"
    storage.close()


def test_adopts_an_upload_queued_before_the_gateway_persisted_its_id(tmp_path, monkeypatch):
    source = tmp_path / "production"
    source.write_bytes(b"complete file")
    runner = WorkspaceFixture(source)
    storage = Storage(tmp_path / "catalog", namespace="test")
    copies = CloudCopies(tmp_path / "catalog", storage, runner)
    copies.submit("production", mode=CopyMode.SNAPSHOT)
    interrupted = copies._claim()
    enqueue = copies._queued_upload

    def lose_receipt(*args, **kwargs):
        enqueue(*args, **kwargs)
        raise sqlite3.OperationalError("simulated gateway crash")

    with monkeypatch.context() as patch:
        patch.setattr(copies, "_queued_upload", lose_receipt)
        with pytest.raises(sqlite3.OperationalError):
            copies._copy(interrupted)
    (scheduled,) = storage.jobs.list_jobs()
    assert copies.status("production").copy.state == CopyState.COPYING
    source.unlink()
    restarted = CloudCopies(tmp_path / "catalog", storage, runner)
    with restarted.worker():
        assert done(restarted, "production").state == CopyState.COPIED
    (completed,) = storage.jobs.list_jobs()
    assert completed.id == scheduled.id
    assert storage.read("production") == b"complete file"
    assert not list(restarted.staging.iterdir())
    storage.close()


def test_direct_copy_recovers_the_same_sdk_job_after_queue_receipt_loss(tmp_path, monkeypatch):
    source = tmp_path / "production"
    source.write_bytes(b"complete file")
    runner = WorkspaceFixture(source)
    with closing(Storage(tmp_path / "catalog", namespace="test")) as storage:
        copies = CloudCopies(tmp_path / "catalog", storage, runner)
        copies.submit("production")
        interrupted = copies._claim()
        enqueue = storage.jobs.enqueue_upload

        def lose_receipt(*args, **kwargs):
            enqueue(*args, **kwargs)
            raise sqlite3.OperationalError("simulated gateway crash")

        with monkeypatch.context() as patch:
            patch.setattr(storage.jobs, "enqueue_upload", lose_receipt)
            with pytest.raises(sqlite3.OperationalError):
                copies._copy(interrupted)

        (scheduled,) = storage.jobs.list_jobs()
        restarted = CloudCopies(tmp_path / "catalog", storage, runner)
        with restarted.worker():
            assert done(restarted, "production").state == CopyState.COPIED
        (completed,) = storage.jobs.list_jobs()
        assert completed.id == scheduled.id
        assert storage.read("production") == source.read_bytes()
        assert not copies.staging.exists()


@pytest.mark.parametrize("policy", [UploadPolicy.VERSIONED, UploadPolicy.LATEST_ONLY])
def test_copy_policy_controls_history_and_preserves_a_separate_destination(tmp_path, policy):
    source = tmp_path / "production"
    source.write_bytes(b"original")
    runner = WorkspaceFixture(source)
    storage = Storage(tmp_path / "catalog", namespace="test")
    copies = CloudCopies(tmp_path / "catalog", storage, runner)
    with copies.worker():
        copies.submit("production", "independent", UploadPolicy.CREATE_ONLY)
        assert done(copies, "production").path == "independent"
        assert storage.read("independent") == b"original"
        copies.submit("production", policy=policy)
        assert done(copies, "production").state == CopyState.COPIED
        source.write_bytes(b"edited")
        copies.submit("production", policy=policy)
        assert done(copies, "production").state == CopyState.COPIED
        assert storage.read("production") == b"edited"
        assert storage.read("independent") == b"original"
        assert len(storage.versions.list_versions("production").entries) == int(policy == UploadPolicy.VERSIONED)
        assert not copies.staging.exists()
    storage.close()


def test_runner_stream_compares_the_version_at_the_end(monkeypatch):
    calls = []

    def fixture(request):
        assert request.headers["authorization"] == "Bearer fixture"
        if request.method == "POST":
            return httpx.Response(200, json={"path": "movie.wav", "is_file": True})
        calls.append(request)
        return httpx.Response(
            200, headers={"Content-Length": "3", "ETag": '"a"' if len(calls) < 3 else '"b"'},
            stream=httpx.ByteStream(b"abc"),
        )

    runner = RunnerFiles("http://runner.test", {"Authorization": "Bearer fixture"}, httpx.Timeout(2))
    monkeypatch.setattr(runner, "_client", lambda: httpx.Client(
        transport=httpx.MockTransport(fixture), headers=runner.headers,
    ))
    version = runner.version("movie.wav")
    with pytest.raises(SourceChanged):
        list(runner.blocks("movie.wav", version))
    assert len(calls) == 3 and all(request.url.params["path"] == "movie.wav" for request in calls)


@pytest.mark.anyio
async def test_live_runner_uses_conditional_ranges_and_keeps_staging_empty(
    tmp_path, monkeypatch, serve_app,
):
    from runner import app as runner_app
    from runner import core

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    monkeypatch.setattr(core, "ROOT", workspace)
    monkeypatch.setattr(core, "JOBS", jobs)
    monkeypatch.setattr(runner_app, "RUNNER_TOKEN", "test-runner")
    # The test suite also imports the standalone module using the runner entrypoint.
    monkeypatch.setattr(runner_app.core, "ROOT", workspace)
    monkeypatch.setattr(runner_app.core, "JOBS", jobs)
    payload = b"original-render" * 100_000
    source = workspace / "movie.wav"
    source.write_bytes(payload)

    def transfer(runner):
        old = runner.version("movie.wav")
        access = runner.access(RangeSource("workspace", "movie.wav", old.etag, old.size))
        with access.open(10, 20) as part:
            assert part.read(20) == payload[10:30]
        with closing(Storage(tmp_path / "catalog", namespace="test")) as storage:
            copies = CloudCopies(tmp_path / "catalog", storage, runner)
            with copies.worker():
                copies.submit("movie.wav")
                receipt = done(copies, "movie.wav")
                assert receipt.state == CopyState.COPIED
                assert receipt.received == len(payload)
                assert receipt.sha256 == hashlib.sha256(payload).hexdigest()
            assert storage.read("movie.wav") == payload
            assert not copies.staging.exists()
            storage.jobs.register_sink("workspace", runner.sink)
            job = storage.jobs.restore("movie.wav", "out/movie.wav", provider="workspace")
            receiver = runner.sink(job.id, "out/movie.wav", len(payload), receipt.sha256)
            assert receiver.resume() == 0
            receiver.append(0, payload[:100])
            assert receiver.resume() == 100
            assert storage.jobs.cancel(job.id).state == "cancelled"
            assert not list((workspace / "out").iterdir())
            assert source.read_bytes() == payload
        source.write_bytes(payload[::-1])
        with pytest.raises(SourceChanged):
            with access.open(10, 20):
                pytest.fail("A changed revision must fail before reading any bytes")

    async with serve_app(runner_app.app) as url:
        runner = RunnerFiles(url, {"Authorization": "Bearer test-runner"}, httpx.Timeout(5))
        await asyncio.to_thread(transfer, runner)


@pytest.mark.parametrize("mode", list(CopyMode))
def test_request_protects_destination_before_claim(tmp_path, mode):
    source = tmp_path / "input"
    source.write_bytes(b"stale")
    with closing(Storage(tmp_path / "catalog", namespace="test")) as store:
        copies = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(source))
        copies.submit("src", "movie", UploadPolicy.LATEST_ONLY, mode)
        item = store.save("movie", b"first")
        store.save("movie", b"second", replace_sha256=item.sha256)
        with copies.worker():
            assert done(copies, "src").state == CopyState.FAILED
        assert store.read("movie") == b"second"
        assert len(store.versions.list_versions("movie").entries) == 1


def test_receipt_rechecks_original_and_destination(tmp_path):
    source = tmp_path / "input"
    source.write_bytes(b"initial")
    with closing(Storage(tmp_path / "catalog", namespace="test")) as store:
        copies = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(source))
        with copies.worker():
            copies.submit("src", "dest")
            assert done(copies, "src").current
        source.write_bytes(b"edited")
        assert not copies.status("src").copy.current
        source.write_bytes(b"initial")
        store.rename("dest", "other")
        status = copies.status("src").copy
        assert not status.current and status.error


@pytest.mark.parametrize("mode", list(CopyMode))
def test_retry_cancel_and_quota_wait_use_sdk_state(tmp_path, mode):
    source = tmp_path / "input"
    source.write_bytes(b"version")
    with closing(Storage(tmp_path / "catalog", namespace="test", quota_bytes=0)) as store:
        copies = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(source))
        copies.submit("src", mode=mode)
        copies._copy(copies._claim())
        job, = store.jobs.run_pending()
        receipt = copies.status("src").copy
        assert receipt.state == CopyState.WAITING and receipt.error == "QuotaExceeded" and receipt.retry_at
        store.jobs.cancel(job.id)
        copies._run_uploads()
        assert copies.status("src").copy.state == CopyState.CANCELLED
        store.admin.set_quota(None)
        store.jobs.retry(job.id)
        restarted = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(source))
        with restarted.worker():
            assert done(restarted, "src").current
        assert store.read("src") == b"version"


def test_slow_first_copy_does_not_block_second_file(tmp_path):
    slow = tmp_path / "slow"
    slow.write_bytes(b"one")
    fast = tmp_path / "fast"
    fast.write_bytes(b"two")
    first = WorkspaceFixture(slow)
    second = WorkspaceFixture(fast)

    class Workspace:
        def version(self, path):
            return (first if path=="slow" else second).version(path)

        def access(self, source):
            return (first if source.locator=="slow" else second).access(source)

    first.release.clear()
    with closing(Storage(tmp_path / "catalog", namespace="test")) as store:
        copies = CloudCopies(tmp_path / "catalog", store, Workspace())
        with copies.worker():
            try:
                copies.submit("slow")
                deadline = time.monotonic() + 3
                while copies.status("slow").copy.state != CopyState.VERIFYING:
                    assert time.monotonic() < deadline
                    time.sleep(.02)
                copies.submit("fast")
                assert done(copies, "fast").current
                assert not store.exists("slow")
            finally:
                first.release.set()
            assert done(copies, "slow").current


def test_explicit_discard_removes_snapshot_but_cancel_keeps_retry(tmp_path):
    source = tmp_path / "input"
    source.write_bytes(b"video")
    with closing(Storage(tmp_path / "catalog", namespace="test", quota_bytes=0)) as store:
        copies = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(source))
        copies.submit("src", mode=CopyMode.SNAPSHOT)
        copies._copy(copies._claim())
        (job,) = store.jobs.run_pending()
        stage = copies._stage_path(copies._row("src"))
        store.jobs.cancel(job.id)
        copies._run_uploads()
        assert stage.is_file()
        store.jobs.discard_work(job.id)
        assert not stage.exists() and source.read_bytes() == b"video"


def test_current_copy_requires_object_presence(tmp_path):
    src = tmp_path / "input"
    src.write_bytes(b"video")
    with closing(Storage(tmp_path / "catalog", namespace="test")) as store:
        copies = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(src))
        with copies.worker():
            copies.submit("input")
            assert done(copies, "input").current
        store._objects.op.delete(store._record("input").key)
        receipt = copies.status("input").copy
        assert receipt.current is False and receipt.error


def test_watch_failure_and_stale_discovery_are_observable(tmp_path):
    source = tmp_path / "outputs"
    source.mkdir()
    with closing(Storage(tmp_path / "catalog", namespace="test")) as store:
        copies = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(tmp_path / "unused"))
        wid = store.backups.watch(source, "out")
        source.rename(tmp_path / "moved")
        store.backups.tick()
        assert store.backups.status(wid).error
        copies._pulse("transfers")
        copies._heartbeats["discovery"] = time.time() - 120
        health = copies.health()
        assert health["watch_errors"] and health["discovery_stalled"]
        assert not health["scheduler_stalled"]


def test_restore_hash_is_outside_catalog_writer(tmp_path, monkeypatch):
    from runner import app as bridge
    from gateway.cloud_copy import WorkspaceSink
    from contextlib import contextmanager

    monkeypatch.setattr(bridge.core, "ROOT", tmp_path)

    class Direct:
        def _call(self, name, **args):
            return getattr(bridge, name)(**args)

    class Sink(WorkspaceSink):
        def append(self, offset, data):
            bridge.append_restore(self.job, self.path, offset, data, hashlib.sha256(data).hexdigest())

    with closing(Storage(tmp_path / "catalog", namespace="test")) as store:
        store.save("video", b"data")
        store.jobs.register_sink("workspace", lambda *a: Sink(Direct(), *a))
        store.jobs.restore("video", "target", provider="workspace")
        held = False
        locked = store._db.locked

        @contextmanager
        def lock():
            nonlocal held
            with locked() as c:
                held = True
                try:
                    yield c
                finally:
                    held = False

        digest = bridge._digest
        checked = []

        def record(path):
            checked.append(held)
            return digest(path)

        monkeypatch.setattr(store._db, "locked", lock)
        monkeypatch.setattr(bridge, "_digest", record)
        assert store.jobs.run_pending()[0].state == "done"
        assert checked == [False]


def test_older_manual_receipt_does_not_hide_newer_watch(tmp_path):
    from mcp_storage import UploadOrigin

    source = tmp_path / "input"
    source.write_bytes(b"old")
    with closing(Storage(tmp_path / "catalog", namespace="test")) as store:
        copies = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(source))
        with copies.worker():
            copies.submit("src", "old")
            assert done(copies, "src").current
        source.write_bytes(b"new")
        version = copies.runner.version("src")
        job = store.jobs.enqueue_upload(
            "new", source, origin=UploadOrigin("src", version.etag, time.time_ns())
        )
        store.jobs.run_pending()
        receipt = copies.status("src").copy
        assert receipt.current and receipt.path == "new" and receipt.job_id == job.id
        assert receipt.historical


def test_published_sdk_can_read_receipts_but_cannot_release_without_watch_fence(tmp_path, monkeypatch):
    from mcp_storage import Conflict

    source = tmp_path / "input"
    source.write_bytes(b"keep")
    with closing(Storage(tmp_path / "catalog", namespace="test")) as store:
        for obj, method in (
            (store.jobs, "register_snapshot_cleanup"),
            (store.admin, "payload_present"),
            (store.backups, "record_release"),
        ):
            monkeypatch.delattr(type(obj), method, raising=False)
        copies = CloudCopies(tmp_path / "catalog", store, WorkspaceFixture(source))
        with copies.worker():
            copies.submit("input")
            receipt = done(copies, "input")
            assert receipt.current
        with pytest.raises(Conflict, match="Release requires"):
            copies.release("input", receipt.sha256)
        assert source.read_bytes() == b"keep"
