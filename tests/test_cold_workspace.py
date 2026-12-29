"""Exercise the gateway, actual runner HTTP protocol and a new pair of roots."""

import asyncio
import hashlib
from contextlib import closing

import httpx
import pytest
from mcp_storage import S3, EncryptionPolicy, LocalKeyProvider, Storage, UploadPolicy

from gateway.cloud_copy import CloudCopies, CopyMode, CopyState, RunnerFiles
from runner import app as bridge


@pytest.mark.anyio
@pytest.mark.parametrize("encrypted", [False, True])
@pytest.mark.parametrize("mode", list(CopyMode))
@pytest.mark.parametrize("policy", [UploadPolicy.VERSIONED, UploadPolicy.LATEST_ONLY])
async def test_rebuild_workspace_and_catalog_over_http(
    tmp_path, local_s3, serve_app, monkeypatch, encrypted, mode, policy
):
    """The bucket survives. No original workspace, catalog or queue is mounted."""
    provider = S3(
        "archive", "us-east-1", "https://s3.example.test", "test", "test", prefix="root"
    )
    key = (
        EncryptionPolicy(LocalKeyProvider({"trial": b"t" * 32}), "trial")
        if encrypted
        else None
    )
    original = tmp_path / "workspace"
    original.mkdir()
    new = tmp_path / "empty"
    new.mkdir()
    monkeypatch.setattr(bridge.core, "ROOT", original)
    monkeypatch.setattr(bridge, "RUNNER_TOKEN", "test-only")
    monkeypatch.setattr(bridge, "_fingerprints", {})
    monkeypatch.setattr(bridge, "_fingerprint_cost", 0)
    source = "Séquence 1.mov"
    destination = "Productions/Film 1/montage.mov"
    data = b"new frame" * 35000
    digest = hashlib.sha256(data).hexdigest()

    def connect(address, folder):
        runner = RunnerFiles(
            address, {"Authorization": "Bearer test-only"}, httpx.Timeout(10)
        )
        assert runner.compatible()
        root = tmp_path / folder
        store = Storage(
            root, namespace="test", s3=provider, cloud_recovery=True, encryption=key
        )
        try:
            store.jobs.enable_history("workspace")
            store.jobs.register_sink("workspace", runner.sink)
            copies = CloudCopies(root, store, runner)
        except Exception:
            store.close()
            raise
        return store, copies

    def save(address):
        store, copies = connect(address, "host")
        with closing(store):
            store.admin.set_quota(3 * len(data))
            for contents in (b"old frame", data):
                (original / source).write_bytes(contents)
                copies.submit(source, destination, policy=policy, mode=mode)
                copies._copy(copies._claim())
                (job,) = store.jobs.run_pending()
                assert job.state == "done", job.error
                copies._run_uploads()
                status = copies.status(source).copy
                assert status.state == CopyState.COPIED and status.current, status
                assert store.read(destination) == contents
            assert store.admin.audit_recovery().tree_matches
            return job.id

    def recover(address, job_id):
        store, copies = connect(address, "cold")
        with closing(store):
            status = copies.status(source).copy
            assert status is not None and status.historical and not status.current, (
                status
            )
            assert status.job_id == job_id and status.path == destination
            assert (
                status.sha256 == digest
                and status.mode == mode
                and status.policy == policy
            )
            assert store.admin.quota().limit_bytes == 3 * len(data)
            assert len(store.versions.list_versions(destination).entries) == int(
                policy == UploadPolicy.VERSIONED
            )
            assert store.admin.audit_recovery().tree_matches
            restore = store.jobs.restore(destination, source, provider="workspace")
            (done,) = store.jobs.run_pending()
            assert done.id == restore.id and done.state == "done", done.error
            assert (new / source).read_bytes() == data
            assert store.admin.verify(destination)["sha256"] == digest
            assert not list(new.glob(".mcs-restore-*"))

    async with serve_app(bridge.app) as address:
        job_id = await asyncio.to_thread(save, address)
    original.rename(tmp_path / "detached-workspace")
    (tmp_path / "host").rename(tmp_path / "detached-host")
    monkeypatch.setattr(bridge.core, "ROOT", new)
    monkeypatch.setattr(bridge, "_fingerprints", {})
    monkeypatch.setattr(bridge, "_fingerprint_cost", 0)
    async with serve_app(bridge.app) as address:
        await asyncio.to_thread(recover, address, job_id)
