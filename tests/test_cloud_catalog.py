import hashlib
import json
import lzma

import opendal
import pytest
import zstandard
from mcp_storage import S3, Compression, Storage

from gateway import cloud_catalog


def test_published_catalog_restores_remote_files_without_local_database(tmp_path, monkeypatch):
    remote = tmp_path / "bucket"
    operator = opendal.Operator

    def fake_s3(scheme, **options):
        if scheme == "s3":
            return operator("fs", root=str(remote / options["root"]))
        return operator(scheme, **options)

    monkeypatch.setattr(opendal, "Operator", fake_s3)
    monkeypatch.setattr(cloud_catalog, "Operator", fake_s3)
    provider = S3("archive", "us-east-1", "https://s3.example.test", "test", "test", prefix="root")
    local = tmp_path / "catalog"
    payloads = {
        "audio/voix.wav": b"voice",
        "studio/Cléopâtre.txt": b"text\n" * 10_000,
        "studio/notes.txt": b"notes\n" * 10_000,
    }
    storage = Storage(local, namespace="sandbox", s3=provider)
    storage.save("audio/voix.wav", payloads["audio/voix.wav"], compression=Compression.NONE)
    storage.save("studio/Cléopâtre.txt", payloads["studio/Cléopâtre.txt"], compression=Compression.ARCHIVE)
    storage.save("studio/notes.txt", payloads["studio/notes.txt"], compression=Compression.FAST)
    other_storage = Storage(local, namespace="another", s3=provider)
    other_storage.save("private.txt", b"different namespace")
    assert cloud_catalog.CloudCatalog(local, provider, "sandbox").publish() == 3
    storage.close()
    other_storage.close()
    (local / "catalog.sqlite3").unlink()

    snapshot = remote / "root/sandbox" / cloud_catalog.RECOVERY_KEY
    original = snapshot.read_bytes()
    fresh_storage = Storage(local, namespace="sandbox", s3=provider)
    try:
        with pytest.raises(ValueError, match="missing files"):
            cloud_catalog.CloudCatalog(local, provider, "sandbox").publish()
        assert snapshot.read_bytes() == original
    finally:
        fresh_storage.close()

    manifest = json.loads(original)
    assert manifest["version"] == 1
    assert [entry["path"] for entry in manifest["files"]] == list(payloads)
    assert {entry["codec"] for entry in manifest["files"]} == {"raw", "zstd", "xz"}
    for entry in manifest["files"]:
        with (remote / entry["object_key"]).open("rb") as payload:
            if entry["codec"] == "zstd":
                with zstandard.ZstdDecompressor().stream_reader(payload) as decoded:
                    data = decoded.read()
            elif entry["codec"] == "xz":
                data = lzma.decompress(payload.read())
            else:
                assert entry["codec"] == "raw"
                data = payload.read()
        assert data == payloads[entry["path"]]
        assert len(data) == entry["size"]
        assert hashlib.sha256(data).hexdigest() == entry["sha256"]
