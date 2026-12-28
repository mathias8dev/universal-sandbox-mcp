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
