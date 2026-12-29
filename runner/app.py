from __future__ import annotations
from contextlib import ExitStack, asynccontextmanager
from itertools import islice
from pathlib import Path
import json, re, threading
import asyncio, hashlib, os, stat, uuid, subprocess, hmac
from fastapi import FastAPI, Request, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
import core

@asynccontextmanager
async def lifespan(app):
    core.recover()
    yield

app = FastAPI(title='Private sandbox runner', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

RUNNER_TOKEN = os.environ.get('RUNNER_TOKEN', '')

@app.middleware('http')
async def authenticate_runner(request: Request, call_next):
    # The production entrypoints require the token; health contains no private data.
    if request.url.path != '/health':
        if not RUNNER_TOKEN or not hmac.compare_digest(request.headers.get('authorization','').encode(), ('Bearer '+RUNNER_TOKEN).encode()):
            return JSONResponse({'error':'unauthorized'},status_code=401)
    return await call_next(request)

@app.get('/health')
def health():
    required = {
        "file_info",
        "watch_root",
        "watch_page",
        "watch_exists",
        "file_fingerprint",
        "release_revision",
        "restore_file",
        "prepare_restore",
        "discard_restore",
    }
    return {"ok": True, "storage_bridge": 2 if required <= OPS.keys() else 0}


# Gateway-to-runner traffic is authenticated, even on the private bridge.
# An authenticated user already has full shell authority inside the sandbox.
# Existing KVM guests refresh only app.py and core.py on service start.
# Keep private storage RPCs in this entrypoint for in-place upgrades.
def file_revision(info):
    stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return '"' + hashlib.sha256(repr(stamp).encode()).hexdigest() + '"'


def _path(name: str) -> Path:
    if name and any(part in ('', '.', '..') for part in name.split('/')):
        raise ValueError('Expected a workspace-relative path')
    path = core.ROOT / name
    if path != core.path_for(name):
        raise HTTPException(412, 'Workspace path redirected')
    return path


def watch_root(root: str) -> dict:
    info = _path(root).lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise HTTPException(412, 'Watch a directory')
    return {'identity': f'{info.st_dev}:{info.st_ino}'}


def _entry(root, identity, relative):
    if watch_root(root)['identity'] != identity:
        raise HTTPException(412, 'Watched directory replaced')
    return _path('/'.join(filter(None, (root, relative))))


def watch_exists(root: str, identity: str, relative: str) -> dict:
    path = _entry(root, identity, relative)
    try:
        path.lstat()
    except FileNotFoundError:
        return {'exists': False}
    return {'exists': True}


_readers = {}
_lock = threading.Lock()
# Unrelated scans must not wait for a large file's integrity check.
_release_locks = tuple(threading.Lock() for _ in range(32))


def watch_page(root: str, identity: str, folder: str, position: int, limit: int) -> dict:
    if position < 0 or not 1 <= limit <= 500:
        raise ValueError('Invalid discovery window')
    path = _entry(root, identity, folder)
    with _lock:
        cached = _readers.pop(path, None)
        if cached and cached[0] != position:
            cached[1].close()
            cached = None
        with cached[1] if cached else ExitStack() as stack:
            if cached:
                entries = cached[2]
            else:
                try:
                    entries = stack.enter_context(os.scandir(path))
                except FileNotFoundError:
                    return {'entries': [], 'next_position': None}
                for _ in islice(entries, position):
                    pass
            result = []
            names = [entry.name for entry in islice(entries, limit)]
            for name in names:
                try:
                    name.encode('utf-8')
                    info = (path / name).lstat()
                except (UnicodeError, FileNotFoundError):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if re.fullmatch(r'\.mcs-(restore-[a-f0-9]{32}|release-[a-f0-9]{64})', name):
                        continue
                    result.append(dict(name=name, directory=True))
                if stat.S_ISREG(info.st_mode):
                    result.append(
                        dict(name=name, directory=False, size=info.st_size, revision=file_revision(info))
                    )
            cursor = position + limit if len(names) == limit else None
            if cursor is not None:
                if len(_readers) >= 64:
                    _readers.pop(next(iter(_readers)))[1].close()
                _readers[path] = cursor, stack.pop_all(), entries
    return {'entries': result, 'next_position': cursor}


def _digest(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise HTTPException(412, 'Expected a regular file')
        return hashlib.file_digest(f, 'sha256').hexdigest()


def _sync(directory):
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def release_revision(path: str, revision: str, sha256: str) -> dict:
    """Isolate a particular inode before unlink. Retry the same receipt after interruption."""
    source = _path(path)
    token = hashlib.sha256(json.dumps([path, revision, sha256]).encode()).hexdigest()
    directory = source.parent / ('.mcs-release-' + token)
    retained = directory / 'original'
    record = directory / "identity"
    with _release_locks[hash(path) % len(_release_locks)]:
        if not directory.exists():
            if not source.exists():
                return {'released': True}
            directory.mkdir(mode=0o700)
        if directory.is_symlink() or not directory.is_dir():
            raise HTTPException(412, 'Unexpected release marker')
        if not os.path.lexists(retained):
            try:
                if not os.path.lexists(source):
                    record.unlink(missing_ok=True)
                    directory.rmdir()
                    return {'released': True}
                info = source.lstat()
                if not stat.S_ISREG(info.st_mode) or file_revision(info) != revision:
                    raise HTTPException(412, 'Source changed before release')
                record.unlink(missing_ok=True)
                with record.open("x") as stream:
                    json.dump([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns], stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                _sync(directory)
                if file_revision(source.lstat()) != revision:
                    raise HTTPException(412, 'Source modified while verifying')
                source.rename(retained)
                _sync(directory)
            except Exception:
                if not os.path.lexists(retained):
                    record.unlink(missing_ok=True)
                    directory.rmdir()
                raise
        # A rename changes ctime. Recheck bytes and identity at the isolated name.
        try:
            before = retained.lstat()
            expected = [before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns]
            if (
                not stat.S_ISREG(before.st_mode)
                or json.loads(record.read_text()) != expected
                or _digest(retained) != sha256
                or file_revision(before) != file_revision(retained.lstat())
            ):
                raise HTTPException(412, 'Source changed during release')
        except Exception:
            if not os.path.lexists(source):
                os.link(retained, source, follow_symlinks=False)
                retained.unlink()
                record.unlink(missing_ok=True)
                directory.rmdir()
            raise
        retained.unlink()
        record.unlink()
        directory.rmdir()
        _sync(source.parent)
        return {'released': True}


def _restore_paths(job, path, *, create=True):
    if not re.fullmatch('[a-f0-9]{32}', job) or not path:
        raise ValueError('Invalid restore')
    target = _path(path)
    stage = target.parent / ('.mcs-restore-' + job)
    if create:
        stage.mkdir(parents=True, exist_ok=True, mode=0o700)
    if stage.is_symlink() or (stage.exists() and not stage.is_dir()):
        raise HTTPException(412, 'Invalid staging directory')
    return target, stage / 'data', stage / 'receipts'


def discard_restore(job: str, path: str) -> dict:
    """Drop only the two private files of an unpublished restore."""
    _, data, receipts = _restore_paths(job, path, create=False)
    try:
        fd = os.open(data.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {'discarded': True}
    try:
        for name in (data.name, receipts.name):
            try:
                os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                pass
        os.fsync(fd)
    finally:
        os.close(fd)
    data.parent.rmdir()
    _sync(data.parent.parent)
    return {'discarded': True}


def _private(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise HTTPException(412, 'Unexpected restore file')
    return os.fdopen(fd, 'r+b')


_prepared_restores = {}


def prepare_restore(job: str, path: str, size: int, sha256: str, published_only: bool = False) -> dict:
    """Verify outside the catalog lock. Cache only the exact, checked revision."""
    target, data, _ = _restore_paths(job, path, create=False)
    if published_only and not target.exists():
        return {"published": False}
    candidate = target if published_only or target.exists() else data
    before = candidate.lstat()
    revision = file_revision(before)
    if (
        not stat.S_ISREG(before.st_mode)
        or (candidate == data and before.st_nlink != 1)
        or before.st_size != size
        or _digest(candidate) != sha256
        or file_revision(candidate.lstat()) != revision
    ):
        raise HTTPException(412, 'Restore verification failed')
    if published_only:
        return {"published": True}
    with _lock:
        if len(_prepared_restores) >= 1024:
            _prepared_restores.pop(next(iter(_prepared_restores)))
        _prepared_restores[job] = (candidate, size, sha256, revision)
    return {"revision": revision}


def restore_file(
    job: str, path: str, size: int, sha256: str, commit: bool = False, verified_revision: str | None = None
) -> dict:
    target, data, receipts = _restore_paths(job, path, create=False)
    if commit or target.exists():
        candidate = target if target.exists() else data
        if verified_revision is None:
            verified_revision = prepare_restore(job, path, size, sha256)["revision"]
        before = candidate.lstat()
        with _lock:
            prepared = _prepared_restores.pop(job, None)
        if (
            prepared != (candidate, size, sha256, verified_revision)
            or file_revision(before) != verified_revision
        ):
            raise HTTPException(412, "Restore changed before publication")
        if candidate == target:
            if data.parent.exists():
                discard_restore(job, path)
            return {"offset": size}
        try:
            os.link(data, target, follow_symlinks=False)
        except FileExistsError:
            raise HTTPException(412, 'Restore destination occupied') from None
        published = target.lstat()
        # link changes ctime. Check content metadata and identity across publication.
        if (
            not os.path.samestat(before, published)
            or published.st_nlink != 2
            or (published.st_size, published.st_mtime_ns) != (size, before.st_mtime_ns)
        ):
            if os.path.samestat(before, published) and os.path.samestat(published, target.lstat()):
                target.unlink()
            raise HTTPException(412, 'Restore changed during publication')
        _sync(target.parent)
    else:
        _restore_paths(job, path)
        with _private(data) as f, _private(receipts) as log:
            offset, valid = 0, 0
            for line in log:
                try:
                    length, digest = json.loads(line)
                    if not 0 < length <= size - offset:
                        break
                    check = hashlib.sha256()
                    left = length
                    while left:
                        piece = f.read(min(left, 1024**2))
                        if not piece:
                            break
                        check.update(piece)
                        left -= len(piece)
                    if left or check.hexdigest() != digest:
                        break
                except (ValueError, TypeError):
                    break
                valid += len(line)
                offset += length
            log.truncate(valid)
            f.truncate(offset)
        return {'offset': offset}
    if data.parent.exists():
        discard_restore(job, path)
    return {'offset': size}


def append_restore(job: str, path: str, offset: int, block: bytes, digest: str):
    _, data, receipts = _restore_paths(job, path)
    if not block or hashlib.sha256(block).hexdigest() != digest:
        raise HTTPException(412, 'Restore block checksum mismatch')
    with _private(data) as f, _private(receipts) as log:
        if f.seek(0, os.SEEK_END) != offset:
            raise HTTPException(412, 'Restore offset changed')
        f.write(block)
        f.flush()
        os.fsync(f.fileno())
        log.seek(0, os.SEEK_END)
        log.write((json.dumps([len(block), digest]) + '\n').encode())
        log.flush()
        os.fsync(log.fileno())
    return {'offset': offset + len(block)}


_fingerprints = {}
_fingerprint_cost = 0


def file_fingerprint(path: str, revision: str, block_size: int):
    global _fingerprint_cost
    if block_size <= 0:
        raise ValueError('Invalid fingerprint block size')
    source = core.path_for(path)
    if file_revision(source.lstat()) != revision:
        raise HTTPException(412, 'Workspace file revision changed')
    key = (source, revision, block_size)
    with _lock:
        cached = _fingerprints.get(key)
        if cached is not None:
            return cached
    digest, blocks = hashlib.sha256(), []
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or file_revision(info) != revision:
            raise HTTPException(412, 'Workspace file revision changed')
        left = info.st_size
        while left:
            block = hashlib.sha256()
            remaining = min(block_size, left)
            while remaining:
                data = file.read(min(remaining, 1024**2))
                if not data:
                    raise HTTPException(412, 'Workspace file revision changed')
                digest.update(data)
                block.update(data)
                remaining -= len(data)
                left -= len(data)
            blocks.append(block.hexdigest())
        if file_revision(os.fstat(file.fileno())) != revision or file_revision(source.stat()) != revision:
            raise HTTPException(412, 'Workspace file revision changed')
    result = {'sha256': digest.hexdigest(), 'blocks': blocks}
    # Bound cached hashes, not the size or number of transferable files.
    with _lock:
        cost = len(blocks) + 1
        if key not in _fingerprints and cost <= 131072:
            while _fingerprint_cost + cost > 131072:
                old = _fingerprints.pop(next(iter(_fingerprints)))
                _fingerprint_cost -= len(old['blocks']) + 1
            _fingerprints[key] = result
            _fingerprint_cost += cost
    return result


OPS = {
    'watch_root':watch_root, 'watch_page':watch_page,
    'watch_exists':watch_exists, 'release_revision':release_revision,
    'restore_file':restore_file, 'discard_restore':discard_restore,
    'execute_command':core.execute,'start_job':core.start,'get_job_status':core.get,'cancel_job':core.cancel,'list_jobs':core.list_jobs,
    'open_terminal':core.terminal_open,'send_terminal':core.terminal_send,'terminal_key':core.terminal_key,'read_terminal':core.terminal_read,
    'list_terminals':core.terminal_list,'close_terminal':core.terminal_close,'list_files':core.list_files,'write_file':core.write_file,
    'remove_file':core.remove_file,'create_workspace':core.create_workspace,
    'read_file':lambda path,offset=0,limit=16384,encoding='text': core.read_chunk(core.path_for(path),offset,limit,encoding),
    'file_fingerprint':file_fingerprint, 'prepare_restore':prepare_restore,
    'file_info':lambda path: {'path':core.relative(core.path_for(path)), 'size':core.path_for(path).stat().st_size, 'is_file':core.path_for(path).is_file()},
}
class Call(BaseModel):
    operation: str
    arguments: dict = Field(default_factory=dict)

@app.post('/call')
def call(body: Call):
    if body.operation not in OPS: raise HTTPException(404,'Unknown operation')
    try: return OPS[body.operation](**body.arguments)
    except (ValueError,TypeError, OSError, subprocess.SubprocessError) as e:
        raise HTTPException(400,str(e)) from e

@app.get('/file')
def get_file(path: str, request: Request):
    try:
        source = core.path_for(path)
        info = source.stat()
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError(path)
    except (ValueError, OSError) as error:
        raise HTTPException(404, str(error)) from error
    revision = file_revision(info)
    if request.headers.get('if-match', revision) != revision:
        raise HTTPException(412, 'Workspace file revision changed')
    return FileResponse(
        source, filename=source.name, media_type='application/octet-stream',
        stat_result=info, headers={'etag': revision},
    )

@app.put('/file')
async def put_file(request:Request,path:str):
    try:
        p=core.path_for(path); p.parent.mkdir(parents=True,exist_ok=True)
    except (ValueError,OSError) as e: raise HTTPException(400,str(e)) from e
    tmp=p.parent/('.upload-'+uuid.uuid4().hex)
    count=0
    try:
        with tmp.open('wb') as f:
            async for chunk in request.stream():
                await asyncio.to_thread(f.write,chunk); count+=len(chunk)
        os.replace(tmp,p)
    finally: tmp.unlink(missing_ok=True)
    return {'path':core.relative(p),'size':count}


@app.put('/restore')
async def restore_block(request: Request, job: str, path: str, offset: int, digest: str):
    data = await request.body()
    return await asyncio.to_thread(append_restore, job, path, offset, data, digest)
