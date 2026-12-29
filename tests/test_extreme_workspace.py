"""Sparse files exercise the real runner without needing a terabyte of scratch.

Set MCS_RUN_LARGE=1 to hash every logical byte of both large files.
The HTTP checks never transfer the entire sparse file.
"""

import hashlib
import os
from time import monotonic

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from runner import app as bridge

MIB = 1024**2
GIB = 1024**3
BLOCK = 128 * MIB
SIZES = [100 * GIB + 1, 1024 * GIB]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge.core, "ROOT", tmp_path)
    monkeypatch.setattr(bridge, "RUNNER_TOKEN", "fixture")
    monkeypatch.setattr(bridge, "_fingerprints", {})
    monkeypatch.setattr(bridge, "_fingerprint_cost", 0)
    return tmp_path / "movie"


@pytest.mark.parametrize("size", [2 * GIB + 1, 4 * GIB + 7, *SIZES])
def test_http_range_around_large_offsets(workspace, size):
    with workspace.open("wb") as stream:
        stream.truncate(size)
        stream.seek(size - 4)
        stream.write(b"tail")
    revision = bridge.file_revision(workspace.stat())
    with TestClient(bridge.app, headers={"Authorization": "Bearer fixture"}) as client:
        for request_range in (f"{size - 4}-", "-4", f"{size - 4}-{size + 8}"):
            result = client.get(
                "/file?path=movie",
                headers={
                    "Range": "bytes=" + request_range,
                    "If-Match": revision,
                },
            )
            assert result.status_code == 206
            assert result.content == b"tail"
            assert (
                result.headers["content-range"] == f"bytes {size - 4}-{size - 1}/{size}"
            )
        assert (
            client.get(
                "/file?path=movie", headers={"Range": f"bytes={size}-"}
            ).status_code
            == 416
        )
        workspace.write_bytes(b"new")
        stale = client.get(
            "/file?path=movie", headers={"Range": "bytes=-4", "If-Match": revision}
        )
        assert stale.status_code == 412


@pytest.mark.skipif(
    os.getenv("MCS_RUN_LARGE") != "1", reason="Full 100 GiB and 1 TiB reads"
)
@pytest.mark.parametrize("size", SIZES)
def test_full_logical_fingerprint(workspace, size):
    with workspace.open("wb") as output:
        output.truncate(size)
        output.seek(size - 1)
        output.write(b"X")
    revision = bridge.file_revision(workspace.stat())
    start = monotonic()
    result = bridge.file_fingerprint("movie", revision, BLOCK)
    blocks = result["blocks"]
    expected = hashlib.sha256()
    zeros = bytes(MIB)
    for _ in range(BLOCK // MIB):
        expected.update(zeros)
    assert len(blocks) == (size + BLOCK - 1) // BLOCK
    assert set(blocks[:-1]) == {expected.hexdigest()}
    tail = hashlib.sha256()
    left = (size - 1) % BLOCK
    while left:
        tail.update(zeros[:left])
        left -= min(left, MIB)
    tail.update(b"X")
    assert blocks[-1] == tail.hexdigest()
    assert bridge.file_fingerprint("movie", revision, BLOCK) == result
    print(
        "fingerprinted",
        size,
        "bytes",
        len(blocks),
        "blocks",
        monotonic() - start,
        "seconds",
    )
    workspace.write_bytes(b"new")
    with pytest.raises(HTTPException) as stale:
        bridge.file_fingerprint("movie", revision, BLOCK)
    assert stale.value.status_code == 412
