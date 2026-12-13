import hashlib
import threading
import time
from pathlib import Path

import httpx
import pytest
from mcp_storage import Missing, Storage

from gateway.cloud_copy import CloudCopies, CopyState, RunnerFiles, SourceChanged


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


def test_missing_recovery_catalog_can_be_retried_without_workspace_file(tmp_path):
    source = tmp_path / "production"
    source.write_bytes(b"complete file")
    runner = WorkspaceFixture(source)
    storage = Storage(tmp_path / "catalog", namespace="test")
    publication_attempts = []

    def publish():
        publication_attempts.append(storage.exists("production"))
        if len(publication_attempts) == 2:
            raise OSError("B2 catalog write interrupted")
        return int(publication_attempts[-1])

    copies = CloudCopies(tmp_path / "catalog", storage, runner, publish_catalog=publish)
    with copies.worker():
        copies.submit("production")
        failed = done(copies, "production")
        assert failed.state == CopyState.FAILED and "recovery catalog" in failed.error
        assert failed.sha256 == hashlib.sha256(b"complete file").hexdigest()
        assert publication_attempts == [False, True]

    source.unlink()
    with copies.worker():
        copies.submit("production")
        assert done(copies, "production").state == CopyState.COPIED
        assert runner.describe_calls == 1
        assert publication_attempts == [False, True, True, True]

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
