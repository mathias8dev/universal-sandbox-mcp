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
        assert runner.describe_calls == 1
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
        source.write_bytes(payload[::-1])
        with pytest.raises(SourceChanged):
            with access.open(10, 20):
                pytest.fail("A changed revision must fail before reading any bytes")

    async with serve_app(runner_app.app) as url:
        runner = RunnerFiles(url, {"Authorization": "Bearer test-runner"}, httpx.Timeout(5))
        await asyncio.to_thread(transfer, runner)
