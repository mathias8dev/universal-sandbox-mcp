import json
from contextlib import closing

import pytest
import cloud_catalog
from mcp.server.fastmcp import FastMCP
from mcp_storage import S3, IntegrityError, Storage

from gateway import cloud_files


@pytest.fixture
def cloud_archive(local_s3, monkeypatch):
    remote, fake_s3 = local_s3
    monkeypatch.setattr(cloud_catalog, "Operator", fake_s3)
    provider = S3("archive", "us-east-1", "https://s3.example.test", "test", "test", prefix="root")
    monkeypatch.setattr(S3, "from_env", lambda *_: provider)
    root = remote / "root" / cloud_files.NAMESPACE
    return provider, root


def legacy_manifest(root, entries):
    path = root / cloud_catalog.RECOVERY_KEY
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": 1, "files": [{"path": entry.path, "sha256": entry.sha256} for entry in entries]}
    path.write_text(json.dumps(data))
    return path


def test_upgrades_the_legacy_catalog_and_cold_recovers_with_versions(cloud_archive, tmp_path):
    provider, remote = cloud_archive
    root = tmp_path / "original-catalog"
    namespace = cloud_files.NAMESPACE
    with closing(Storage(root, namespace=namespace, s3=provider)) as before:
        first = before.save("productions/file", b"before")
        manifest = legacy_manifest(remote, [first])
        legacy = manifest.read_bytes()

    cloud = cloud_files.register_cloud_files(FastMCP("migration"), root, {})
    assert cloud is not None
    assert (remote / cloud_catalog.SDK_CHECKPOINT).is_file()
    assert cloud.storage.read(first.path) == b"before"
    second = cloud.storage.save(first.path, b"after", replace_sha256=first.sha256)
    cloud.storage.close()
    assert manifest.read_bytes() == legacy

    cold = cloud_files.register_cloud_files(FastMCP("recovery"), tmp_path / "new-volume", {})
    assert cold is not None
    assert cold.storage.read(first.path) == b"after"
    (prior,) = cold.storage.versions.list_versions(first.path).entries
    assert prior.file.sha256 == first.sha256
    cold.storage.versions.restore_version(first.path, prior.id, second.sha256)
    assert cold.storage.read(first.path) == b"before"
    cold.storage.close()


def test_refuses_to_replace_legacy_recovery_with_a_partial_catalog(cloud_archive, tmp_path):
    provider, remote = cloud_archive
    namespace = cloud_files.NAMESPACE
    with closing(Storage(tmp_path / "original", namespace=namespace, s3=provider)) as before:
        existing = before.save("retained", b"present")
        missing = before.save("another", b"absent from partial volume")
    manifest = legacy_manifest(remote, [existing, missing])
    original = manifest.read_bytes()
    partial_root = tmp_path / "partial"
    with closing(Storage(partial_root, namespace=namespace, s3=provider)) as partial:
        partial.save(existing.path, b"present")
    with pytest.raises(IntegrityError, match="missing files"):
        cloud_catalog.check_legacy_catalog(partial_root, provider, namespace)
    assert cloud_files.register_cloud_files(FastMCP("incomplete"), partial_root, {}) is None
    assert manifest.read_bytes() == original
    assert not (remote / cloud_catalog.SDK_CHECKPOINT).exists()


def test_empty_legacy_placeholder_allows_startup(cloud_archive, tmp_path):
    _, remote = cloud_archive
    manifest = legacy_manifest(remote, [])
    cloud = cloud_files.register_cloud_files(FastMCP("empty"), tmp_path / "empty", {})
    assert cloud is not None
    assert not manifest.exists()
    assert (remote / cloud_catalog.SDK_CHECKPOINT).is_file()
    assert cloud.storage.list_files().files == []
    cloud.storage.close()


@pytest.mark.parametrize("encrypted", [False, True])
def test_watch_config_quota_and_lazy_audit_after_volume_loss(cloud_archive, tmp_path, monkeypatch, encrypted):
    import base64

    if encrypted:
        monkeypatch.setenv("UNIVERSAL_SANDBOX_STORAGE_KEYRING", json.dumps({
            "active":"test", "keys":{"test":base64.b64encode(b"k"*32).decode()},
        }))
    class Source:
        def identify(self, root):
            return "root-a"

        def access(self, source):
            raise AssertionError("Unexpected transfer")

        def sink(self, *args):
            raise AssertionError("Unexpected restore")

    runner = Source()
    first = cloud_files.register_cloud_files(FastMCP("first"), tmp_path / "first", {}, runner)
    assert first
    with closing(first.storage) as store:
        store.admin.set_quota(100000)
        store.save("movie", b"sample" * 10000)
        cfg = store.backups.watch_folder("local", "remote", exclude=["*.tmp"], release_local=True)
        from gateway.cloud_copy import CloudCopies, SourceVersion, CopyMode
        import hashlib
        blob = b"private local sample"
        runner.version = lambda path: SourceVersion(hashlib.sha256(blob).hexdigest(),len(blob))
        runner.blocks = lambda *args: (part for part in [blob])
        copies = CloudCopies(first.root, store, runner)
        copies.submit("source.mp4","movies/file.mp4",mode=CopyMode.SNAPSHOT)
        copies._copy(copies._claim())
        completed, = store.jobs.run_pending()
        assert completed.state == "done"
    cold = cloud_files.register_cloud_files(FastMCP("cold"), tmp_path / "cold", {}, runner)
    assert cold
    with closing(cold.storage) as store:
        assert store.admin.quota().limit_bytes == 100000
        copies = CloudCopies(cold.root, store, runner)
        receipt = copies.status("source.mp4").copy
        assert receipt.current and receipt.job_id == completed.id
        assert store.jobs.status(receipt.job_id) == completed
        assert receipt.path == "movies/file.mp4" and receipt.mode == CopyMode.SNAPSHOT
        assert store.jobs.run_pending() == []
        restored = store.backups.status(cfg.id)
        assert restored.paused and restored.release_local and restored.exclude == ["*.tmp"]
        assert not store.admin.audit_recovery().items[0].issues
        assert not store.backups.resume(cfg.id).paused
        store.backups.unwatch(cfg.id)
    third = cloud_files.register_cloud_files(FastMCP("third"), tmp_path / "third", {}, runner)
    assert third
    with closing(third.storage) as store:
        assert not store.backups.list_watches()
