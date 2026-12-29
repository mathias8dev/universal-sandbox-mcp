"""Cross-project recovery and health checks with isolated storage and workspaces."""

import asyncio
import hashlib
import os
from contextlib import closing

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp_storage import S3, Permission, Storage, WatchEntry, WatchPage
from mcp_storage.cloud_tree import CloudTree
from test_cloud_copy import WorkspaceFixture
from test_mcp_integration_gate import m as gate

from gateway.cloud_copy import CloudCopies, CopyMode, WorkspaceSink
from maintenance.template.app import TOOL_PERMISSIONS, create_app, watched_folders
from runner import app as bridge


@pytest.fixture
def provider(local_s3):
    return S3(
        "archive", "us-east-1", "https://s3.example.test", "test", "test", prefix="root"
    )


@pytest.fixture
def store(tmp_path, provider):
    with closing(
        Storage(tmp_path / "host", namespace="test", s3=provider, cloud_recovery=True)
    ) as s:
        s.jobs.enable_history("workspace")
        yield s


@pytest.mark.parametrize("interrupt", [False, True])
def test_cancel_after_published_restore_reconciles_receipt(
    store, provider, tmp_path, monkeypatch, interrupt
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(bridge.core, "ROOT", workspace)

    class Direct:
        def _call(self, operation, **args):
            return bridge.OPS[operation](**args)

    class Sink(WorkspaceSink):
        def commit(self):
            super().commit()
            publications.append(self.job)

        def append(self, offset, data):
            bridge.append_restore(
                self.job, self.path, offset, data, hashlib.sha256(data).hexdigest()
            )

    publications = []
    store.jobs.register_sink("workspace", lambda *args: Sink(Direct(), *args))
    store.save("video", b"frame")
    job = store.jobs.restore("video", "output", provider="workspace")
    write = CloudTree.write_record

    def fail_receipt(tree, key, *args, **kwargs):
        if "/jobs/" in key:
            raise ConnectionError("receipt unavailable")
        return write(tree, key, *args, **kwargs)

    with monkeypatch.context() as change:
        if interrupt:
            change.setattr(CloudTree, "write_record", fail_receipt)
        (first,) = store.jobs.run_pending()
    target = workspace / "output"
    assert target.read_bytes() == b"frame"
    inode = target.stat().st_ino
    if interrupt:
        assert first.state == "waiting" and first.error == "ConnectionError"
        store.jobs.cancel(job.id)
        store.jobs.run_pending()
    assert target.read_bytes() == b"frame" and target.stat().st_ino == inode
    assert publications == [job.id]
    with closing(
        Storage(tmp_path / "fresh", namespace="test", s3=provider, cloud_recovery=True)
    ) as cold:
        cold.jobs.enable_history("workspace")
        receipts = {j.id: j.state for j in cold.jobs.list_jobs()}
        assert (store.jobs.status(job.id).state, receipts.get(job.id)) == (
            "done",
            "done",
        )


@pytest.mark.parametrize("new_request", [False, True])
def test_cancelled_snapshot_retry_remains_bound_to_original_job(
    store, tmp_path, new_request
):
    source = tmp_path / "movie"
    source.write_bytes(b"old")
    copies = CloudCopies(tmp_path / "host", store, WorkspaceFixture(source))
    copies.submit("src", "first", mode=CopyMode.SNAPSHOT)
    copies._copy(copies._claim())
    (job,) = store.jobs.list_jobs()
    assert store.jobs.cancel(job.id).state == "cancelled"
    copies._run_uploads()
    source.write_bytes(b"new")
    if new_request:
        copies.submit("src", "other", mode=CopyMode.SNAPSHOT)
    assert store.jobs.retry(job.id).state == "queued"
    (retried,) = store.jobs.run_pending()
    assert (retried.state, retried.error) == ("done", None)
    assert store.read("first") == b"old"
    assert source.read_bytes() == b"new"
    assert not list(copies.staging.iterdir())


@pytest.mark.parametrize("outcome", ["manual", "refused", "released", "lost-ack", "guard-refused"])
def test_mirror_distinguishes_confirmed_release_and_later_user_deletion(
    store, tmp_path, outcome, monkeypatch
):
    original = tmp_path / "movie"
    original.write_bytes(b"first")
    reader = WorkspaceFixture(original)

    class Source:
        version = reader.version
        access = reader.access

        def identify(self, root):
            return "source"

        def page(self, root, identity, relative, position, limit):
            if not original.exists():
                return WatchPage([], None)
            info = self.version("movie")
            return WatchPage([WatchEntry("movie", False, info.etag, info.size)], None)

        def exists(self, root, identity, relative):
            return original.exists()

        def release(self, source, digest):
            if outcome == "refused":
                raise ConnectionError("failed before removal")
            original.unlink()
            if outcome == "lost-ack":
                raise ConnectionError("lost reply after removal")

    runner = Source()
    store.backups.register_source("workspace", runner)
    copies = CloudCopies(tmp_path / "host", store, runner)
    watch = store.backups.watch_folder("src", "dst", delete_remote=True)
    (job,) = store.backups.run_pending()
    assert job.state == "done"
    if outcome == "guard-refused":
        def offline(*args):
            raise ConnectionError("provider unavailable before unlink")

        with monkeypatch.context() as change:
            change.setattr(store._objects, "verify", offline)
            change.setattr(runner, "version", offline)
            with pytest.raises(ConnectionError):
                copies.release("src/movie", job.sha256)
        assert original.is_file()
    elif outcome == "refused":
        with pytest.raises(ConnectionError):
            copies.release("src/movie", job.sha256)
        assert original.is_file()
        assert store.backups.scan(watch.id, force=True)
    elif outcome == "released":
        assert copies.release("src/movie", job.sha256)["released"]
    elif outcome == "lost-ack":
        with pytest.raises(ConnectionError):
            copies.release("src/movie", job.sha256)
        assert not original.exists()
    released = outcome in ("released", "lost-ack")
    if not released:
        original.unlink()
    assert store.backups.scan(watch.id, force=True)
    assert (store.exists("dst/movie"), store.admin.stats().trashed) == (
        released,
        int(not released),
    )


@pytest.mark.parametrize("online", [True, False])
def test_factory_ping_distinguishes_provider_health_without_watches(
    provider, tmp_path, monkeypatch, online
):
    for key in list(os.environ):
        if key.startswith("MCP_STORAGE_"):
            monkeypatch.delenv(key)
    options = {"namespace": "ping", "s3": provider, "cloud_recovery": True}

    async def ping(app):
        async with create_connected_server_and_client_session(app) as client:
            reply = await client.call_tool("ping", {})
            assert not reply.isError
            return reply.structuredContent

    with (
        closing(
            Storage(tmp_path / "app", permissions=set(Permission), **options)
        ) as operator,
        closing(
            Storage(tmp_path / "app", permissions=TOOL_PERMISSIONS, **options)
        ) as public,
        watched_folders(operator) as health,
    ):
        app = create_app(store=public, worker_health=health)
        if not online:

            def unavailable(*args, **kwargs):
                raise ConnectionError("provider unavailable")

            monkeypatch.setattr(type(operator._objects.op), "exists", unavailable)
            with pytest.raises(ConnectionError):
                operator.admin.health()
        else:
            assert operator.admin.health()["provider"]
        assert asyncio.run(ping(app)).get("storage_ok") is online


@pytest.mark.parametrize(
    "storage",
    [
        None,
        {},
        {"ok": True, "configured": False},
        {"ok": True, "configured": True, "runner_compatible": True, "degraded": True},
        {"ok": True, "configured": True, "runner_compatible": True, "degraded": False},
    ],
)
def test_maintenance_gate_requires_confirmed_storage_when_cloud_expected(storage):
    class Session:
        def call(self, operation, arguments):
            if operation == "list_mcps":
                return []
            assert operation == "infrastructure_status"
            services = {
                key: {"status": "running"}
                for key in ("runner", "gateway", "keycloak", "db")
            }
            if storage is not None:
                services["gateway"]["storage"] = storage
            return {"mode": "kvm", "services": services}

    if storage and storage.get("configured") and not storage.get("degraded"):
        gate.check_read(Session(), "maintenance", cloud=True)
    else:
        with pytest.raises(gate.CheckError):
            gate.check_read(Session(), "maintenance", cloud=True)
