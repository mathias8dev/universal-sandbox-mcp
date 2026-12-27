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
    Conflict, Direction, Job, JobState, Missing, RangeAccess, RangeFingerprint, RangeSource, Storage, UploadPolicy,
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

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "CopyStatus":
        return cls(row["destination"] or row["path"], CopyState(row["state"]), row["size"],
                   row["received"], row["sha256"], row["error"])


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
        self._stop = Event()
        self._wake = Event()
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
                ("destination", "TEXT"), ("job_id", "TEXT"), ("policy", "TEXT NOT NULL DEFAULT 'skip_unchanged'"),
                ("mode", "TEXT NOT NULL DEFAULT 'snapshot'"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE copies ADD COLUMN {name} {definition}")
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

    def status(self, path: str) -> CopyResult:
        row = self._row(path)
        if row is None:
            return CopyResult(None)
        status = CopyStatus.from_row(row)
        if row["mode"] == CopyMode.DIRECT and row["job_id"] and status.state == CopyState.VERIFYING:
            try:
                job = self.storage.jobs.status(row["job_id"])
            except Missing:
                pass
            else:
                status = replace(status, received=job.confirmed, sha256=job.sha256)
        return CopyResult(status)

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
        if known and known["state"] in ACTIVE:
            if not self._same_request(known, destination, policy, mode):
                raise Conflict("Another Cloud copy of this workspace file is in progress")
            return CopyResult(CopyStatus.from_row(known))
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
        with self._connection() as conn:
            try:
                row = conn.execute(
                    """INSERT INTO copies(path, destination, policy, mode, etag, size, requested, state, received)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0)
                    ON CONFLICT(path) DO UPDATE SET destination=excluded.destination, policy=excluded.policy,
                    mode=excluded.mode,
                    etag=excluded.etag, size=excluded.size, requested=excluded.requested, state='queued',
                    received=0, sha256=NULL, error=NULL, job_id=NULL
                    WHERE copies.state IN ('copied', 'failed') RETURNING *""",
                    (path, destination, policy, mode, version.etag, version.size, time.time_ns()),
                ).fetchone()
            except sqlite3.IntegrityError:
                raise Conflict("Another copy is using this Cloud destination") from None
            if row is None:
                row = conn.execute("SELECT * FROM copies WHERE path=?", (path,)).fetchone()
                if not self._same_request(row, destination, policy, mode):
                    raise Conflict("Another Cloud copy of this workspace file is in progress")
        self._wake.set()
        return CopyResult(CopyStatus.from_row(row))

    def _claim(self) -> sqlite3.Row | None:
        with self._connection() as conn:
            return conn.execute(
                """UPDATE copies SET state='copying', received=CASE WHEN sha256 IS NULL THEN 0 ELSE size END
                WHERE path=(SELECT path FROM copies WHERE state='queued'
                   ORDER BY (destination IS NOT NULL AND sha256 IS NOT NULL) DESC, requested LIMIT 1)
                AND state='queued' RETURNING *"""
            ).fetchone()

    def _stage_path(self, row: sqlite3.Row) -> Path:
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

    def _queued_upload(self, destination: str, policy: UploadPolicy, staged: Path, *, resuming: bool) -> Job:
        try:
            return self.storage.jobs.enqueue_upload(destination, staged, policy=policy)
        except Conflict:
            if not resuming:
                raise
            # This gateway owns the SDK queue. A process can stop between
            # enqueuing the upload and recording its ID in the copy receipt.
            after = None
            size = staged.stat().st_size
            while page := self.storage.jobs.list_jobs(after=after):
                for job in page:
                    if (job.path == destination and job.direction == Direction.UPLOAD
                            and job.policy == policy and job.size == size and job.state == JobState.QUEUED):
                        return job
                after = page[-1].id
            raise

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
            request_id = hashlib.sha256(self._stage_path(row).name.encode()).hexdigest()[:32]
            job = self.storage.jobs.enqueue_upload(
                destination, RangeSource("workspace", path, row["etag"], size),
                policy=UploadPolicy(row["policy"]), request_id=request_id,
            )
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
        job = self._queued_upload(destination, UploadPolicy(row["policy"]), staged, resuming=resuming)
        with self._connection() as conn:
            conn.execute(
                "UPDATE copies SET state='verifying', destination=?, received=size, sha256=?, job_id=? WHERE path=?",
                (destination, expected, job.id, path),
            )

    def _finish(self, row: sqlite3.Row, error: str | None = None, *, digest: str | None = None) -> None:
        state = CopyState.FAILED if error else CopyState.COPIED
        self._stage_path(row).unlink(missing_ok=True)
        with self._connection() as conn:
            conn.execute(
                """UPDATE copies SET state=?, error=?, job_id=NULL,
                   received=CASE WHEN ?='copied' THEN size ELSE received END,
                   sha256=COALESCE(?,sha256) WHERE path=?""",
                (state, error, state, digest, row["path"]),
            )

    def _run_uploads(self) -> None:
        with self._connection() as conn:
            rows = conn.execute("SELECT * FROM copies WHERE state='verifying' AND job_id IS NOT NULL").fetchall()
        if not rows:
            return
        self.storage.jobs.run_pending()
        for row in rows:
            try:
                job = self.storage.jobs.status(row["job_id"])
            except Missing:
                self._finish(row, "The Cloud transfer record is missing. Retry the copy.")
                continue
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
                self.storage.jobs.discard_work(job.id)
                if job.error == "SourceChanged":
                    error = "The workspace file has changed."
                elif job.error == "Conflict" and job.policy in {UploadPolicy.SKIP_UNCHANGED, UploadPolicy.CREATE_ONLY}:
                    error = "A different file already exists at this Cloud path, or the destination changed."
                elif job.error == "Conflict":
                    error = "The Cloud destination changed before verification."
                else:
                    error = "Could not verify the file and recovery catalog in Cloud. Try again."
                self._finish(row, error)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            row = self._claim()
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
                try:
                    self._run_uploads()
                except Exception as exc:
                    LOGGER.error("Cloud transfer pass failed (%s)", type(exc).__name__)
            if row is None:
                self._wake.wait(timeout=1)

    @contextmanager
    def worker(self) -> Iterator[None]:
        self._stop.clear()
        with self._connection() as conn:
            conn.execute(
                "UPDATE copies SET state='queued' WHERE state IN ('copying', 'verifying') AND job_id IS NULL"
            )
        thread = Thread(target=self._run, name="workspace-cloud-copy", daemon=True)
        thread.start()
        try:
            yield
        finally:
            self._stop.set()
            self._wake.set()
            thread.join(timeout=3)
