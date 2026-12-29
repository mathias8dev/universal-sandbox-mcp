"""Copy a stable workspace file to the catalog using the runner's private stream."""

import hashlib
import logging
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from threading import Event, Thread

import httpx
from mcp_storage import (
    WatchEntry, WatchPage, Conflict, IntegrityError, Job, JobState, Missing, RangeAccess, RangeFingerprint, RangeSource, Storage, UploadPolicy, UploadOrigin,
)
from mcp_storage.model import logical

LOGGER = logging.getLogger(__name__)
CHUNK = 1024 * 1024


class CopyState(StrEnum):
    QUEUED = "queued"
    COPYING = "copying"
    VERIFYING = "verifying"
    COPIED = "copied"
    FAILED = "failed"
    WAITING = "waiting"
    CANCELLED = "cancelled"


ACTIVE = (CopyState.QUEUED, CopyState.COPYING, CopyState.VERIFYING)


class SourceChanged(Conflict):
    pass


class SourceUnavailable(Missing):
    pass


class WorkerStopping(Exception):
    pass


class CopyMode(StrEnum):
    DIRECT = "direct"
    SNAPSHOT = "snapshot"


@dataclass(frozen=True)
class SourceVersion:
    etag: str
    size: int


@dataclass(frozen=True)
class CopyStatus:
    path: str
    state: CopyState
    size: int
    received: int
    sha256: str | None
    error: str | None

    job_id: str | None = None
    policy: UploadPolicy = UploadPolicy.SKIP_UNCHANGED
    mode: CopyMode = CopyMode.DIRECT
    current: bool | None = None
    historical: bool = False
    retry_at: float | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "CopyStatus":
        return cls(row["destination"] or row["path"], CopyState(row["state"]), row["size"],
                   row["received"], row["sha256"], row["error"], row["job_id"],
                   UploadPolicy(row["policy"]), CopyMode(row["mode"]))


@dataclass(frozen=True)
class CopyResult:
    copy: CopyStatus | None

    def payload(self) -> dict:
        return asdict(self)


class RunnerFiles:
    def __init__(self, base: str, headers: dict[str, str], timeout: httpx.Timeout):
        self.base = base
        self.headers = headers
        self.timeout = timeout

    def _client(self) -> httpx.Client:
        return httpx.Client(headers=self.headers, timeout=self.timeout, trust_env=False)

    def access(self, source: RangeSource) -> RangeAccess:
        return WorkspaceRange(self, source)

    def _call(self, operation: str, **arguments) -> dict:
        try:
            with self._client() as client:
                response = client.post(self.base + "/call", json={"operation": operation, "arguments": arguments})
            self._check_response(response)
            return response.json()
        except httpx.TransportError as exc:
            raise ConnectionError("Workspace unavailable") from exc

    def compatible(self) -> bool:
        with self._client() as client:
            response = client.get(self.base + "/health", timeout=3)
            return response.status_code == 200 and response.json().get("storage_bridge") == 2

    def identify(self, root: str) -> str:
        return self._call("watch_root", root=root)["identity"]

    def page(self, root: str, identity: str, folder: str, position: int, limit: int) -> WatchPage:
        result = self._call("watch_page", root=root, identity=identity, folder=folder,
                            position=position, limit=limit)
        return WatchPage([WatchEntry(**item) for item in result["entries"]], result["next_position"])

    def exists(self, root: str, identity: str, relative: str) -> bool:
        result = self._call("watch_exists", root=root, identity=identity, relative=relative)
        if type(result.get("exists")) is not bool:
            raise SourceUnavailable("Unconfirmed workspace entry")
        return result["exists"]

    def release(self, source: RangeSource, sha256: str) -> None:
        result = self._call("release_revision", path=source.locator, revision=source.revision, sha256=sha256)
        if result.get("released") is not True:
            raise SourceUnavailable("Release not confirmed")

    def sink(self, job: str, path: str, size: int, sha256: str) -> "WorkspaceSink":
        return WorkspaceSink(self, job, path, size, sha256)

    @staticmethod
    def _check_response(response: httpx.Response) -> None:
        if response.status_code in {412, 416}:
            raise SourceChanged("The workspace file has changed")
        if response.status_code in {408, 429, 500, 502, 503, 504}:
            raise ConnectionError("The runner is temporarily unavailable")
        if not response.is_success:
            raise SourceUnavailable("Workspace file is unavailable")

    @contextmanager
    def _response(self, client: httpx.Client, path: str) -> Iterator[httpx.Response]:
        with client.stream(
            "GET", self.base + "/file", params={"path": path}, headers={"Accept-Encoding": "identity"}
        ) as response:
            self._check_response(response)
            if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
                raise SourceUnavailable("Workspace file is unavailable")
            yield response

    @staticmethod
    def _version(response: httpx.Response) -> SourceVersion:
        etag = response.headers.get("etag")
        length = response.headers.get("content-length", "")
        if not etag or etag.startswith("W/") or not length.isascii() or not length.isdecimal() or len(length) > 19:
            raise SourceUnavailable("Runner did not return a file version and size")
        size = int(length)
        if size >= 2**63:
            raise SourceUnavailable("Workspace file is too large")
        return SourceVersion(etag, size)

    def version(self, path: str) -> SourceVersion:
        with self._client() as client:
            info = client.post(self.base + "/call", json={"operation": "file_info", "arguments": {"path": path}})
            self._check_response(info)
            if info.status_code != 200:
                raise SourceUnavailable("Workspace file is unavailable")
            data = info.json()
            if data.get("is_file") is not True or data.get("path") != path:
                raise SourceUnavailable("Choose a regular file in the workspace")
            with self._response(client, path) as response:
                return self._version(response)

    def blocks(self, path: str, version: SourceVersion) -> Iterator[bytes]:
        with self._client() as client:
            with self._response(client, path) as response:
                if self._version(response) != version:
                    raise SourceChanged("The workspace file has changed")
                yield from response.iter_raw(CHUNK)
            with self._response(client, path) as response:
                if self._version(response) != version:
                    raise SourceChanged("The workspace file changed during the copy")


class WorkspaceSink:
    def __init__(self, runner: RunnerFiles, job: str, path: str, size: int, sha256: str):
        self.runner, self.job, self.path, self.size, self.sha256 = runner, job, path, size, sha256

        self.revision = None

    def prepare_commit(self) -> None:
        self.revision = self.runner._call(
            "prepare_restore", job=self.job, path=self.path, size=self.size, sha256=self.sha256
        )["revision"]

    def _restore(self, commit: bool) -> int:
        return self.runner._call(
            "restore_file",
            job=self.job,
            path=self.path,
            size=self.size,
            sha256=self.sha256,
            commit=commit,
            verified_revision=self.revision,
        )["offset"]

    def resume(self) -> int:
        return self._restore(False)

    def append(self, offset: int, data: bytes) -> None:
        try:
            with self.runner._client() as client:
                reply = client.put(
                    self.runner.base + "/restore",
                    params={
                        "job": self.job,
                        "path": self.path,
                        "offset": offset,
                        "digest": hashlib.sha256(data).hexdigest(),
                    },
                    content=data,
                )
            self.runner._check_response(reply)
            if reply.json()["offset"] != offset + len(data):
                raise Conflict("Unconfirmed restore block")
        except httpx.TransportError as exc:
            raise ConnectionError("Workspace transfer interrupted") from exc

    def commit(self) -> None:
        if self._restore(True) != self.size:
            raise Conflict("Unconfirmed restore")

    def published(self) -> bool:
        result = self.runner._call(
            "prepare_restore", job=self.job, path=self.path, size=self.size,
            sha256=self.sha256, published_only=True,
        )
        if type(result.get("published")) is not bool:
            raise Conflict("Unconfirmed restore publication")
        return result["published"]

    def discard(self) -> None:
        result = self.runner._call("discard_restore", job=self.job, path=self.path)
        if result.get("discarded") is not True:
            raise Conflict("Unconfirmed restore cleanup")


class _RunnerRange:
    def __init__(self, response: httpx.Response):
        self.chunks = response.iter_raw(64 * 1024)
        self.pending = memoryview(b"")

    def read(self, size: int, /) -> bytes:
        if not self.pending:
            self.pending = memoryview(next(self.chunks, b""))
        part, self.pending = self.pending[:size], self.pending[size:]
        return part.tobytes()


class WorkspaceRange:
    def __init__(self, runner: RunnerFiles, source: RangeSource):
        self.runner, self.source = runner, source

    def fingerprint(self, block_size: int) -> RangeFingerprint:
        with self.runner._client() as client:
            try:
                reply = client.post(self.runner.base + "/call", json={
                    "operation": "file_fingerprint",
                    "arguments": {
                        "path": self.source.locator, "revision": self.source.revision,
                        "block_size": block_size,
                    },
                })
            except httpx.TransportError as error:
                raise ConnectionError("The runner is temporarily unavailable") from error
            self.runner._check_response(reply)
            data = reply.json()
            return RangeFingerprint(data["sha256"], tuple(data["blocks"]))

    @contextmanager
    def open(self, offset: int, length: int) -> Iterator[_RunnerRange]:
        end = offset + length - 1
        with self.runner._client() as client:
            try:
                with client.stream(
                    "GET", self.runner.base + "/file", params={"path": self.source.locator},
                    headers={
                        "Range": f"bytes={offset}-{end}", "If-Match": self.source.revision,
                        "Accept-Encoding": "identity",
                    },
                ) as reply:
                    self.runner._check_response(reply)
                    if (
                        reply.status_code != 206
                        or reply.headers.get("etag") != self.source.revision
                        or reply.headers.get("Content-Range") != f"bytes {offset}-{end}/{self.source.size}"
                        or reply.headers.get("Content-Length") != str(length)
                        or reply.headers.get("Content-Encoding", "identity").lower() != "identity"
                    ):
                        raise SourceChanged("The runner did not return the requested workspace revision")
                    yield _RunnerRange(reply)
            except httpx.TransportError as error:
                raise ConnectionError("The workspace transfer was interrupted") from error

    def verify(self) -> None:
        try:
            revision = self.runner.version(self.source.locator)
        except httpx.TransportError as error:
            raise ConnectionError("The runner is temporarily unavailable") from error
        if revision != SourceVersion(self.source.revision, self.source.size):
            raise SourceChanged("The workspace file has changed")


class CloudCopies:
    """Queue versioned runner files for verified Cloud publication."""

    def __init__(self, root: Path, storage: Storage, runner: RunnerFiles):
        self.db = root / "cloud-copies.sqlite3"
        self.staging = root / "workspace-copies"
        self.storage = storage
        self.runner = runner
        self.storage.jobs.register_range_source("workspace", runner.access)
        # Published 0.8.0 does not support host cleanup or a release fence.
        register_cleanup = getattr(self.storage.jobs, "register_snapshot_cleanup", None)
        if register_cleanup:
            register_cleanup(self._discard_snapshot)
        self._stop = Event()
        self._threads: list[Thread] = []
        self._started_at = time.time()
        self._heartbeats: dict[str, float] = {}
        self._errors: dict[str, str] = {}
        self._wake = Event()
        self._reconcile_after = 0
        with self._connection() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS copies (
                   path TEXT PRIMARY KEY, etag TEXT NOT NULL, size INTEGER NOT NULL,
                   requested INTEGER NOT NULL, state TEXT NOT NULL, received INTEGER NOT NULL,
                   sha256 TEXT, error TEXT, destination TEXT, job_id TEXT,
                   policy TEXT NOT NULL DEFAULT 'skip_unchanged', mode TEXT NOT NULL DEFAULT 'direct')"""
            )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(copies)")}
            for name, definition in (
                ("destination", "TEXT"), ("fence", "TEXT"), ("job_id", "TEXT"), ("policy", "TEXT NOT NULL DEFAULT 'skip_unchanged'"),
                ("mode", "TEXT NOT NULL DEFAULT 'snapshot'"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE copies ADD COLUMN {name} {definition}")
            conn.execute("CREATE INDEX IF NOT EXISTS copies_by_job ON copies(job_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS active_copies ON copies(state, requested)")
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS active_copy_destinations
                   ON copies(COALESCE(destination, path)) WHERE state IN ('queued','copying','verifying')"""
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def _row(self, path: str) -> sqlite3.Row | None:
        logical(path)
        with self._connection() as conn:
            return conn.execute("SELECT * FROM copies WHERE path = ?", (path,)).fetchone()

    def _receipt(self, path: str):
        row = self._row(path)
        if row is not None and row["state"] in ACTIVE:
            return row
        # A rebuilt volume can query historical uploads by their logical origin.
        # This receipt never triggers an upload or release by itself.
        recovered = self.storage.jobs.latest_upload(path)
        if not recovered:
            return row
        job, origin = recovered
        if row is not None and row["requested"] >= origin.submitted_ns:
            return row
        return dict(
            path=path,
            destination=job.path,
            size=job.size,
            state=CopyState.COPIED,
            sha256=job.sha256,
            received=job.confirmed,
            job_id=job.id,
            policy=job.policy,
            error=None,
            mode=CopyMode.SNAPSHOT if origin.snapshot else CopyMode.DIRECT,
            etag=origin.revision,
        )

    def status(self, path: str) -> CopyResult:
        row = self._receipt(path)
        if row is None:
            return CopyResult(None)
        status = replace(CopyStatus.from_row(row), historical=isinstance(row, dict))
        if row["job_id"] and status.state != CopyState.COPIED:
            try:
                job = self.storage.jobs.status(row["job_id"])
            except Missing:
                return CopyResult(replace(status, state=CopyState.FAILED, error="Transfer record missing"))
            state = {
                JobState.QUEUED: CopyState.QUEUED,
                JobState.RUNNING: CopyState.VERIFYING,
                JobState.WAITING: CopyState.WAITING,
                JobState.CANCELLED: CopyState.CANCELLED,
                JobState.FAILED: CopyState.FAILED,
                JobState.DONE: CopyState.COPIED,
            }[job.state]
            status = replace(
                status,
                state=state,
                received=job.confirmed,
                sha256=job.sha256 or status.sha256,
                retry_at=job.retry_at if job.state == JobState.WAITING else None,
                error=self._failure(job) if job.state == JobState.FAILED else job.error,
            )
        if status.state == CopyState.COPIED:
            try:
                destination = self.storage.stat(status.path)
                if destination.archived or (destination.size, destination.sha256) != (
                    status.size,
                    status.sha256,
                ):
                    return CopyResult(replace(status, current=False, error="Cloud destination changed"))
                present = getattr(self.storage.admin, "payload_present", None)
                if present is None:
                    valid = self.storage.admin.verify(status.path)["sha256"] == status.sha256
                else:
                    valid = present(status.path, status.sha256)
                if not valid:
                    return CopyResult(
                        replace(status, current=False, error="Cloud payload missing or truncated")
                    )
                if self.runner.version(path) != SourceVersion(row["etag"], row["size"]):
                    return CopyResult(replace(status, current=False, error="Workspace source changed"))
            except (Missing, IntegrityError):
                return CopyResult(replace(status, current=False, error="Source or destination unavailable"))
            except FileNotFoundError:
                return CopyResult(replace(status, current=False, error="Workspace source missing"))
            except (ConnectionError, httpx.TransportError):
                return CopyResult(replace(status, current=None, error="Cannot check workspace revision"))
            status = replace(status, current=True, received=status.size)
        return CopyResult(status)

    @staticmethod
    def _failure(job: Job) -> str:
        if job.error == "SourceChanged":
            return "The workspace file has changed."
        if job.error == "Conflict":
            if job.policy in {UploadPolicy.SKIP_UNCHANGED, UploadPolicy.CREATE_ONLY}:
                return "A different file already exists at this Cloud path, or the destination changed."
            return "The Cloud destination changed before verification."
        return f"Could not verify the file and recovery catalog in Cloud ({job.error})."

    @staticmethod
    def _same_request(row: sqlite3.Row, destination: str, policy: UploadPolicy, mode: CopyMode) -> bool:
        return (row["destination"] or row["path"], row["policy"], row["mode"]) == (destination, policy, mode)

    def submit(
        self, path: str, destination: str | None = None, policy: UploadPolicy = UploadPolicy.SKIP_UNCHANGED,
        mode: CopyMode = CopyMode.DIRECT,
    ) -> CopyResult:
        destination = logical(path if destination is None else destination)
        policy = UploadPolicy(policy)
        mode = CopyMode(mode)
        known = self._row(path)
        if known and known["job_id"] and known["state"] != CopyState.COPIED:
            try:
                self._project(known, self.storage.jobs.status(known["job_id"]))
            except Missing:
                self._finish(known, "Missing transfer record")
            prior = self.status(path).copy
            known = self._row(path)
            if prior and prior.state in (*ACTIVE, CopyState.WAITING) and known and known["state"] == CopyState.FAILED:
                raise Conflict("An earlier SDK transfer is being retried")
        if (
            known and known["state"] == CopyState.FAILED and known["destination"] is None
            and known["sha256"] is not None and self._same_request(known, destination, policy, mode)
        ):
            with self._connection() as conn:
                conn.execute(
                    "UPDATE copies SET state='queued', error=NULL WHERE path=? AND requested=? AND state='failed'",
                    (path, known["requested"]),
                )
            self._wake.set()
            return self.status(path)
        version = self.runner.version(path)
        if known and known["state"] in ACTIVE:
            if not self._same_request(known, destination, policy, mode):
                raise Conflict("Another Cloud copy of this workspace file is in progress")
            if (version.etag, version.size) != (known["etag"], known["size"]):
                raise Conflict("Source changed during an active copy")
            return self.status(path)
        fence = self.storage.jobs.destination_token(destination)
        with self._connection() as conn:
            try:
                row = conn.execute(
                    """INSERT INTO copies(path, destination, policy, mode, etag, size, requested, state, received, fence)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?)
                    ON CONFLICT(path) DO UPDATE SET destination=excluded.destination, policy=excluded.policy,
                    mode=excluded.mode, fence=excluded.fence,
                    etag=excluded.etag, size=excluded.size, requested=excluded.requested, state='queued',
                    received=0, sha256=NULL, error=NULL, job_id=NULL
                    WHERE copies.state IN ('copied', 'failed') RETURNING *""",
                    (path, destination, policy, mode, version.etag, version.size, time.time_ns(), fence),
                ).fetchone()
            except sqlite3.IntegrityError:
                raise Conflict("Another copy is using this Cloud destination") from None
            if row is None:
                row = conn.execute("SELECT * FROM copies WHERE path=?", (path,)).fetchone()
                if row['etag'] != version.etag or not self._same_request(row, destination, policy, mode):
                    raise Conflict("Another Cloud copy of this workspace file is in progress")
        # A submitted job owns its snapshot until completion or explicit discard.
        if (known and not known["job_id"] and known["requested"] != row["requested"]
                and known["state"] == CopyState.FAILED):
            self._stage_path(known).unlink(missing_ok=True)
        self._wake.set()
        return CopyResult(CopyStatus.from_row(row))

    def release(self, path: str, expected_sha256: str) -> dict:
        row = self._receipt(path)
        if row and row["job_id"] and row["state"] != CopyState.COPIED:
            self._project(row, self.storage.jobs.status(row["job_id"]))
            row = self._row(path)
        if not row or row["state"] != CopyState.COPIED or row["sha256"] != expected_sha256:
            raise Conflict("A matching completed copy is required")
        source = RangeSource("workspace", path, row["etag"], row["size"])
        # Persist intent first so discovery cannot turn a release into remote trash.
        record_release = getattr(self.storage.backups, "record_release", None)
        withdraw_release = getattr(self.storage.backups, "withdraw_release", None)
        if record_release is None or withdraw_release is None:
            raise Conflict("Release requires an SDK with watch and recovery checks")
        requested = False

        def remove_original():
            nonlocal requested
            requested = True
            self.runner.release(source, expected_sha256)

        record_release(source)
        try:
            self.storage.lifecycle.release_verified(
                row["destination"] or path, expected_sha256, remove_original
            )
        except Exception:
            # A failed verification cannot have removed anything. Once the
            # request went out, a lost reply may follow a successful unlink.
            try:
                if not requested or self.runner.version(path) == SourceVersion(source.revision, source.size):
                    withdraw_release(source)
            except Exception as check_error:
                LOGGER.warning("Workspace release could not be reconciled (%s)", type(check_error).__name__)
            raise
        return {"path": path, "released": True}

    def _claim(self, mode: CopyMode | None = None) -> sqlite3.Row | None:
        with self._connection() as conn:
            return conn.execute(
                """UPDATE copies SET state='copying', received=CASE WHEN sha256 IS NULL THEN 0 ELSE size END
                WHERE path=(SELECT path FROM copies WHERE state='queued' AND (? IS NULL OR mode=?)
                   ORDER BY (destination IS NOT NULL AND sha256 IS NOT NULL) DESC, requested LIMIT 1)
                AND state='queued' RETURNING *""", (mode,mode)
            ).fetchone()

    def _discard_snapshot(self, origin: UploadOrigin) -> None:
        staged = self._stage_path({"path":origin.path,"requested":origin.submitted_ns})
        staged.unlink(missing_ok=True)
        staged.with_suffix(".partial").unlink(missing_ok=True)

    def _stage_path(self, row: sqlite3.Row | dict) -> Path:
        name = hashlib.sha256(row["path"].encode()).hexdigest()
        return self.staging / f'{name}-{row["requested"]}'

    def _stage(self, row: sqlite3.Row, target: Path) -> str:
        self.staging.mkdir(mode=0o700, exist_ok=True)
        partial = target.with_suffix(".partial")
        partial.unlink(missing_ok=True)
        revision = SourceVersion(row["etag"], row["size"])
        digest = hashlib.sha256()
        received, last_report = 0, time.monotonic()
        try:
            with partial.open("xb") as file, closing(self.runner.blocks(row["path"], revision)) as blocks:
                for block in blocks:
                    if self._stop.is_set():
                        raise WorkerStopping
                    received += len(block)
                    if received > revision.size:
                        raise SourceChanged("The workspace file size changed during the copy")
                    digest.update(block)
                    file.write(block)
                    now = time.monotonic()
                    if now - last_report >= 0.5:
                        with self._connection() as conn:
                            conn.execute("UPDATE copies SET received=? WHERE path=?", (received, row["path"]))
                        last_report = now
                if received != revision.size:
                    raise SourceChanged("The workspace file size changed during the copy")
                if self._stop.is_set():
                    raise WorkerStopping
                file.flush()
                os.fsync(file.fileno())
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)
        with self._connection() as conn:
            conn.execute(
                "UPDATE copies SET received=?, sha256=?, destination=COALESCE(destination,path) WHERE path=?",
                (received, digest.hexdigest(), row["path"]),
            )
        return digest.hexdigest()

    def _queued_upload(self, row: sqlite3.Row, source: Path | RangeSource) -> Job:
        request_id = hashlib.sha256(self._stage_path(row).name.encode()).hexdigest()[:32]
        policy = UploadPolicy(row["policy"])
        if row["fence"] is None and policy in (UploadPolicy.VERSIONED, UploadPolicy.LATEST_ONLY):
            raise Conflict("Legacy request has no destination revision. Resubmit the copy.")
        return self.storage.jobs.enqueue_upload(
            row["destination"] or row["path"], source, policy=policy,
            request_id=request_id, destination_token=row["fence"],
            origin=UploadOrigin(row["path"], row["etag"], row["requested"], row["mode"] == CopyMode.SNAPSHOT),
        )

    def _copy(self, row: sqlite3.Row) -> None:
        path, size = row["path"], row["size"]
        if row["destination"] is None and row["sha256"] is not None:
            # A pre-upgrade copy saved the data and was waiting for its index.
            entry = self.storage.stat(path)
            if (entry.size, entry.sha256) != (size, row["sha256"]):
                raise Conflict("The Cloud destination changed before recovery catalog publication")
            if self.storage.admin.verify(path)["sha256"] != entry.sha256:
                raise Conflict("The Cloud destination changed during verification")
            self._finish(row, digest=entry.sha256)
            return
        if row["mode"] == CopyMode.DIRECT:
            destination = row["destination"] or path
            job = self._queued_upload(row, RangeSource("workspace", path, row["etag"], size))
            with self._connection() as conn:
                conn.execute(
                    "UPDATE copies SET state='verifying', destination=?, job_id=? WHERE path=?",
                    (destination, job.id, path),
                )
            return
        staged = self._stage_path(row)
        expected = row["sha256"]
        resuming = expected is not None and staged.is_file()
        if resuming:
            with staged.open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() != expected:
                    raise SourceChanged("The staged workspace file has changed")
        else:
            expected = self._stage(row, staged)
        destination = row["destination"] or path
        job = self._queued_upload(row, staged)
        with self._connection() as conn:
            conn.execute(
                "UPDATE copies SET state='verifying', destination=?, received=size, sha256=?, job_id=? WHERE path=?",
                (destination, expected, job.id, path),
            )

    def _finish(self, row: sqlite3.Row, error: str | None = None, *, digest: str | None = None) -> None:
        state = CopyState.FAILED if error else CopyState.COPIED
        if not error or not row["job_id"]:
            self._stage_path(row).unlink(missing_ok=True)
        with self._connection() as conn:
            conn.execute(
                """UPDATE copies SET state=?, error=?,
                   received=CASE WHEN ?='copied' THEN size ELSE received END,
                   sha256=COALESCE(?,sha256) WHERE path=? AND requested=?""",
                (state, error, state, digest, row["path"], row["requested"]),
            )

    def _run_uploads(self) -> None:
        # Worker callbacks handle completion. Page through receipts as a fallback
        # for a crash or a separate MCP caller pumping the same SDK queue.
        with self._connection() as conn:
            rows = conn.execute("""SELECT * FROM copies WHERE state='verifying' AND job_id IS NOT NULL
                                  AND requested>? ORDER BY requested LIMIT 64""",
                                (self._reconcile_after,)).fetchall()
        self._reconcile_after = rows[-1]["requested"] if len(rows) == 64 else 0
        for row in rows:
            try:
                job = self.storage.jobs.status(row["job_id"])
            except Missing:
                self._finish(row, "The Cloud transfer record is missing. Retry the copy.")
                continue
            self._project(row, job)

    def _project(self, row, job):
        if job.state == JobState.DONE:
            try:
                entry = self.storage.stat(row["destination"])
            except Missing:
                self._finish(row, "The Cloud destination disappeared after verification.")
            else:
                expected = job.sha256 if row["mode"] == CopyMode.DIRECT else row["sha256"]
                if (entry.size, entry.sha256) != (row["size"], expected):
                    self._finish(row, "The Cloud destination changed after verification.")
                else:
                    self._finish(row, digest=entry.sha256)
        elif job.state in {JobState.FAILED, JobState.CANCELLED}:
            self._finish(row, self._failure(job))

    def _run(self, mode: CopyMode) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            row = self._claim(mode)
            if row is not None:
                try:
                    self._copy(row)
                except (WorkerStopping, sqlite3.Error):
                    with self._connection() as conn:
                        conn.execute("UPDATE copies SET state='queued' WHERE path=?", (row["path"],))
                    continue
                except (SourceChanged, SourceUnavailable, Conflict) as exc:
                    self._finish(row, str(exc))
                except Exception as exc:
                    LOGGER.error("Workspace copy failed (%s)", type(exc).__name__)
                    self._finish(row, "Could not copy the file to Cloud. Try again.")
            if not self._stop.is_set():
                if mode == CopyMode.DIRECT and row is None:
                    self._run_uploads()
                self._pulse(mode)
            if row is None:
                self._wake.wait(timeout=0.25)

    def _pulse(self, name):
        self._heartbeats[name] = time.time()
        self._errors.pop(name, None)

    def _project_finished(self, job: Job):
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM copies WHERE job_id=? AND state <> 'copied'",(job.id,)).fetchone()
        if row:
            self._project(row,job)

    def _watch(self):
        while not self._stop.is_set():
            self.storage.backups.tick()
            self._pulse("discovery")
            self._stop.wait(1)

    def _transfers(self):
        self.storage.jobs.run_worker(
            self._stop,
            poll_seconds=0.15,
            finished=self._project_finished,
            heartbeat=lambda: self._pulse("transfers"),
        )

    def _supervise(self, name, task):
        while not self._stop.is_set():
            try:
                task()
            except Exception as exc:
                self._errors[name] = type(exc).__name__
                LOGGER.error("Cloud worker %s failed (%s)", name, type(exc).__name__)
                self._stop.wait(1)

    def health(self, *, probe=True):
        errors = self._errors.copy()
        live = bool(self._threads) and all(t.is_alive() for t in self._threads)
        pulse = self._heartbeats.copy()
        stalled = time.time() - pulse.get("transfers", self._started_at) > 60
        discovery_stalled = time.time() - pulse.get("discovery", self._started_at) > 60
        status = {
            "ok": live and not stalled and not discovery_stalled and not errors,
            "workers": pulse,
            "errors": errors,
            "scheduler_stalled": stalled,
            "worker_alive": live,
            "discovery_stalled": discovery_stalled,
        }
        if probe:
            try:
                check = getattr(self.storage.backups, "has_errors", None)
                status["watch_errors"] = check() if check else None
            except Exception:
                status["watch_errors"] = True
        return status

    @contextmanager
    def worker(self) -> Iterator[None]:
        self._stop.clear()
        self._started_at = time.time()
        self._heartbeats.clear()
        with self._connection() as conn:
            conn.execute(
                "UPDATE copies SET state='queued' WHERE state IN ('copying', 'verifying') AND job_id IS NULL"
            )
        self._threads = [
            Thread(target=self._supervise, args=(name, task), name="workspace-" + name, daemon=True)
            for name, task in ((CopyMode.DIRECT, lambda: self._run(CopyMode.DIRECT)),
                               (CopyMode.SNAPSHOT, lambda: self._run(CopyMode.SNAPSHOT)),
                               ("transfers", self._transfers), ("discovery", self._watch))
        ]
        for thread in self._threads:
            thread.start()
        try:
            yield
        finally:
            self._stop.set()
            self._wake.set()
            for thread in self._threads:
                thread.join()
            self._run_uploads()
