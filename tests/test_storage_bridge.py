import hashlib
from pathlib import Path

import pytest
from fastapi import HTTPException
from runner import app as bridge


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge.core, "ROOT", tmp_path)
    return tmp_path


def test_restore_resumes_verified_prefix_after_corruption(root):
    job = "a" * 32
    args = (job, "dir/movie", 6, digest(b"abcdef"))
    assert bridge.restore_file(*args)["offset"] == 0
    bridge.append_restore(job, "dir/movie", 0, b"abc", digest(b"abc"))
    bridge.append_restore(job, "dir/movie", 3, b"def", digest(b"def"))
    private = root / "dir" / (".mcs-restore-" + job)
    (private / "data").write_bytes(b"abcxyz")
    assert bridge.restore_file(*args)["offset"] == 3
    assert not (root / "dir/movie").exists()
    bridge.append_restore(job, "dir/movie", 3, b"def", digest(b"def"))
    assert bridge.restore_file(*args, commit=True)["offset"] == 6
    assert bridge.restore_file(*args)["offset"] == 6
    assert (root / "dir/movie").read_bytes() == b"abcdef"
    assert not private.exists()


def test_restore_preserves_concurrent_destination(root):
    args = ("b" * 32, "movie", 3, digest(b"new"))
    bridge.restore_file(*args)
    bridge.append_restore(args[0], args[1], 0, b"new", args[-1])
    (root / "movie").write_bytes(b"concurrent")
    with pytest.raises(HTTPException):
        bridge.restore_file(*args, commit=True)
    assert bridge.discard_restore(*args[:2])["discarded"]
    assert bridge.discard_restore(*args[:2])["discarded"]
    assert list(root.iterdir()) == [root / "movie"]
    assert (root / "movie").read_bytes() == b"concurrent"


def test_discard_does_not_create_directories_or_follow_replaced_staging(root):
    job = "e" * 32
    assert bridge.discard_restore(job, "gone/movie")["discarded"]
    assert not list(root.iterdir())
    (root / "data").write_bytes(b"unrelated")
    (root / (".mcs-restore-" + job)).symlink_to(root)
    with pytest.raises(HTTPException):
        bridge.discard_restore(job, "movie")
    assert (root / "data").read_bytes() == b"unrelated"


def test_release_requires_exact_revision_and_preserves_a_racing_edit(root, monkeypatch):
    p = root / "movie"
    p.write_bytes(b"first")
    revision = bridge.file_revision(p.stat())
    p.write_bytes(b"edited")
    with pytest.raises(HTTPException):
        bridge.release_revision("movie", revision, digest(b"first"))
    assert p.read_bytes() == b"edited"
    revision = bridge.file_revision(p.stat())
    rename = Path.rename

    def race(self, target):
        self.write_bytes(b"concurrent")
        return rename(self, target)

    with monkeypatch.context() as change:
        change.setattr(Path, "rename", race)
        with pytest.raises(HTTPException):
            bridge.release_revision("movie", revision, digest(b"edited"))
    assert p.read_bytes() == b"concurrent"
    assert bridge.release_revision("movie", bridge.file_revision(p.stat()), digest(b"concurrent"))["released"]
    assert not list(root.iterdir())


def test_watch_rejects_replaced_root_and_symlinks(root):
    folder = root / "watch"
    folder.mkdir()
    (folder / "link").symlink_to(root)
    identity = bridge.watch_root("watch")["identity"]
    assert bridge.watch_page("watch", identity, "", 0, 10)["entries"] == []
    folder.rename(root / "old")
    folder.mkdir()
    with pytest.raises(HTTPException):
        bridge.watch_page("watch", identity, "", 0, 10)


def test_watch_long_scan_does_not_nest_directory_handles(root):
    for i in range(1100):
        (root / str(i)).touch()
    identity = bridge.watch_root("")["identity"]
    position = 0
    while position is not None:
        position = bridge.watch_page("", identity, "", position, 1)["next_position"]
    assert root not in bridge._readers


def test_release_preserves_identical_replacement_inode(root, monkeypatch):
    file = root / "episode"
    file.write_bytes(b"same")
    replacement = root / "edited"
    replacement.write_bytes(b"same")
    changed = replacement.stat().st_ino
    rename = Path.rename

    def race(self, target):
        replacement.replace(self)
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", race)
    with pytest.raises(HTTPException):
        bridge.release_revision("episode", bridge.file_revision(file.stat()), digest(b"same"))
    assert file.stat().st_ino == changed


def test_release_recovers_after_interrupted_rename(root, monkeypatch):
    file = root / "episode"
    file.write_bytes(b"episode")
    revision = bridge.file_revision(file.stat())
    with monkeypatch.context() as change:
        change.setattr(bridge, "_digest", lambda _: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            bridge.release_revision("episode", revision, digest(b"episode"))
    assert not file.exists()
    assert bridge.release_revision("episode", revision, digest(b"episode"))["released"]
    assert not list(root.iterdir())


def test_restore_never_reports_changed_staging_as_complete(root, monkeypatch):
    args = ("c" * 32, "out/movie", 3, digest(b"old"))
    bridge.restore_file(*args)
    bridge.append_restore(args[0], args[1], 0, b"old", args[3])
    link = bridge.os.link

    def race(source, target, **kwargs):
        Path(source).write_bytes(b"NEW")
        link(source, target, **kwargs)

    monkeypatch.setattr(bridge.os, "link", race)
    with pytest.raises(HTTPException):
        bridge.restore_file(*args, commit=True)
    assert not (root / args[1]).exists()


def test_restore_occupied_allocates_no_work(root):
    (root / "movie").write_bytes(b"other")
    with pytest.raises(HTTPException):
        bridge.restore_file("d" * 32, "movie", 3, digest(b"old"))
    assert list(root.iterdir()) == [root / "movie"]


def test_watch_distinguishes_private_work_from_real_names(root):
    names = {".mcs-release-film.txt", ".mcs-restore-mine.txt", ".mcs-restore-" + "d" * 32}
    for name in names:
        (root / name).touch()
    (root / (".mcs-restore-" + "b" * 32)).mkdir()
    (root / (".mcs-release-" + "a" * 64)).mkdir()
    page = bridge.watch_page("", bridge.watch_root("")["identity"], "", 0, 20)
    assert {e["name"] for e in page["entries"]} == names


def test_prepared_restore_rechecks_exact_revision(root):
    args = ("f" * 32, "movie", 3, digest(b"old"))
    bridge.restore_file(*args)
    bridge.append_restore(args[0], args[1], 0, b"old", args[3])
    stamp = bridge.prepare_restore(*args)["revision"]
    data = root / (".mcs-restore-" + args[0]) / "data"
    data.write_bytes(b"NEW")
    with pytest.raises(HTTPException):
        bridge.restore_file(*args, commit=True, verified_revision=stamp)
    assert not (root / "movie").exists()


def test_runner_reports_real_bridge_capabilities(monkeypatch):
    assert bridge.health()["storage_bridge"] == 2
    monkeypatch.delitem(bridge.OPS, "watch_page")
    assert not bridge.health()["storage_bridge"]


def test_repeated_fingerprint_is_bound_to_the_source_revision(root, monkeypatch):
    path = root / "video"
    path.write_bytes(b"old")
    stamp = bridge.file_revision(path.stat())
    old = bridge.file_fingerprint("video", stamp, 1024)
    opened = bridge.os.open
    calls = []

    def record(*args, **kwargs):
        calls.append(args[0])
        return opened(*args, **kwargs)

    monkeypatch.setattr(bridge.os, "open", record)
    assert bridge.file_fingerprint("video", stamp, 1024) == old
    assert path not in calls
    path.write_bytes(b"new")
    with pytest.raises(HTTPException):
        bridge.file_fingerprint("video", stamp, 1024)
    assert bridge.file_fingerprint("video", bridge.file_revision(path.stat()), 1024) != old
