"""Copy a stable workspace file to the catalog using the runner's private stream."""

import hashlib
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from threading import Event, Thread

import httpx
from mcp_storage import Conflict, Missing, Storage
from mcp_storage.model import logical
from opendal.exceptions import Error as ObjectStoreError

LOGGER = logging.getLogger(__name__)
CATALOG_LOGGER = logging.getLogger("uvicorn.error.cloud_catalog")
CHUNK = 1024 * 1024
CATALOG_RETRY_SECONDS = 30


class CopyState(StrEnum):
    QUEUED = "queued"
    COPYING = "copying"
    VERIFYING = "verifying"
    COPIED = "copied"
    FAILED = "failed"


ACTIVE = (CopyState.QUEUED, CopyState.COPYING, CopyState.VERIFYING)


class SourceChanged(Exception):
    pass


class SourceUnavailable(Exception):
    pass


class WorkerStopping(Exception):
    pass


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
        return cls(row["path"], CopyState(row["state"]), row["size"], row["received"], row["sha256"], row["error"])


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

    @contextmanager
    def _response(self, client: httpx.Client, path: str) -> Iterator[httpx.Response]:
        with client.stream(
            "GET", self.base + "/file", params={"path": path}, headers={"Accept-Encoding": "identity"}
        ) as response:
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


class CheckedReader:
    """The SDK stages this stream before doing any cloud write."""

    def __init__(self, blocks: Iterator[bytes], size: int, progress: Callable[[int], None], stop: Event):
        self.blocks = blocks
        self.size = size
        self.progress = progress
        self.stop = stop
        self.digest = hashlib.sha256()
        self.received = 0

    def read(self, size: int, /) -> bytes:
        if self.stop.is_set():
            raise WorkerStopping
        chunk = next(self.blocks, b"")
        self.received += len(chunk)
        if self.received > self.size or (not chunk and self.received != self.size):
            raise SourceChanged("The workspace file size changed during the copy")
        self.digest.update(chunk)
        if chunk:
            self.progress(self.received)
        return chunk


class CloudCopies:
    """A single gateway worker drains durable copy requests from the catalog volume."""

    def __init__(
        self, root: Path, storage: Storage, runner: RunnerFiles, *,
        publish_catalog: Callable[[], int] | None = None,
    ):
        self.db = root / "cloud-copies.sqlite3"
        self.storage = storage
        self.runner = runner
        self.publish_catalog = publish_catalog
        self._stop = Event()
        self._wake = Event()
        with self._connection() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS copies (
                path TEXT PRIMARY KEY, etag TEXT NOT NULL, size INTEGER NOT NULL,
                requested INTEGER NOT NULL, state TEXT NOT NULL, received INTEGER NOT NULL,
                sha256 TEXT, error TEXT)"""
            )
            conn.execute('CREATE INDEX IF NOT EXISTS active_copies ON copies(state, requested)')

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.db, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def status(self, path: str) -> CopyResult:
        logical(path)
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM copies WHERE path = ?", (path,)).fetchone()
        return CopyResult(CopyStatus.from_row(row) if row is not None else None)

    def submit(self, path: str) -> CopyResult:
        known = self.status(path)
        if known.copy and known.copy.state in ACTIVE:
            return known
        if known.copy and known.copy.state == CopyState.FAILED and known.copy.sha256 is not None:
            with self._connection() as conn:
                conn.execute(
                    "UPDATE copies SET state='queued', requested=?, error=NULL "
                    "WHERE path=? AND state='failed' AND sha256 IS NOT NULL",
                    (time.time_ns(), path),
                )
            self._wake.set()
            return self.status(path)
        version = self.runner.version(path)
        with self._connection() as conn:
            conn.execute(
                """INSERT INTO copies(path, etag, size, requested, state, received)
                VALUES (?, ?, ?, ?, 'queued', 0)
                ON CONFLICT(path) DO UPDATE SET etag=excluded.etag, size=excluded.size,
                requested=excluded.requested, state='queued', received=0, sha256=NULL, error=NULL
                WHERE copies.state IN ('copied', 'failed')""",
                (path, version.etag, version.size, time.time_ns()),
            )
        self._wake.set()
        return self.status(path)

    def _claim(self) -> sqlite3.Row | None:
        with self._connection() as conn:
            return conn.execute(
                """UPDATE copies SET state=CASE WHEN sha256 IS NULL THEN 'copying' ELSE 'verifying' END,
                   received=CASE WHEN sha256 IS NULL THEN 0 ELSE size END
                WHERE path=(SELECT path FROM copies WHERE state='queued' ORDER BY requested LIMIT 1)
                AND state='queued' RETURNING *"""
            ).fetchone()

    def _update(
        self, path: str, state: CopyState, received: int, *, digest: str | None = None, error: str | None = None,
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                "UPDATE copies SET state=?, received=?, sha256=?, error=? WHERE path=?",
                (state, received, digest, error, path),
            )

    def _copy(self, row: sqlite3.Row) -> None:
        path, size = row["path"], row["size"]
        if row["sha256"] is not None:
            entry = self.storage.stat(path)
            if entry.size != size or entry.sha256 != row["sha256"]:
                raise Conflict("The Cloud destination changed before recovery catalog publication")
            self._complete(path, size, entry.sha256)
            return
        last_report = time.monotonic()

        def progress(received: int) -> None:
            nonlocal last_report
            if time.monotonic() - last_report >= 0.5:
                self._update(path, CopyState.COPYING, received)
                last_report = time.monotonic()

        def blocks() -> Iterator[bytes]:
            yield from self.runner.blocks(path, SourceVersion(row["etag"], size))
            self._update(path, CopyState.VERIFYING, size)

        with closing(blocks()) as stream:
            reader = CheckedReader(stream, size, progress, self._stop)
            try:
                entry = self.storage.save(path, reader)
            except Conflict as conflict:
                # A verified previous attempt may already have published this path.
                try:
                    entry = self.storage.stat(path)
                except Missing:
                    raise conflict from None
                if entry.size != size or entry.sha256 != reader.digest.hexdigest():
                    raise Conflict("A different file already exists at this Cloud path") from None
                for _ in self.storage.iter_bytes(path):
                    if self._stop.is_set():
                        raise WorkerStopping
                if self.storage.stat(path).sha256 != entry.sha256:
                    raise Conflict("The Cloud destination changed during verification") from None
            self._complete(path, size, entry.sha256)

    def _publish_catalog(self) -> bool:
        if self.publish_catalog is None:
            return True
        try:
            count = self.publish_catalog()
        except (ObjectStoreError, sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            # Provider errors can contain private configuration.
            CATALOG_LOGGER.error("Cloud recovery catalog publication failed (%s)", type(exc).__name__)
            return False
        CATALOG_LOGGER.info("Cloud recovery catalog published with %d files", count)
        return True

    def _complete(self, path: str, size: int, digest: str) -> None:
        self._update(path, CopyState.VERIFYING, size, digest=digest)
        if self._publish_catalog():
            self._update(path, CopyState.COPIED, size, digest=digest)
        else:
            self._update(
                path, CopyState.FAILED, size, digest=digest,
                error="File verified in Cloud, but the B2 recovery catalog could not be published. Retry the copy.",
            )

    def _run(self) -> None:
        initial_catalog_pending = self.publish_catalog is not None
        next_catalog_attempt = 0.0
        while not self._stop.is_set():
            self._wake.clear()
            if initial_catalog_pending and time.monotonic() >= next_catalog_attempt:
                initial_catalog_pending = not self._publish_catalog()
                next_catalog_attempt = time.monotonic() + CATALOG_RETRY_SECONDS
            row = self._claim()
            if row is None:
                self._wake.wait(timeout=1)
                continue
            try:
                self._copy(row)
            except WorkerStopping:
                self._update(row["path"], CopyState.QUEUED, 0)
            except (SourceChanged, SourceUnavailable, Conflict) as exc:
                self._update(row["path"], CopyState.FAILED, 0, error=str(exc))
            except Exception as exc:
                # Provider/transport exceptions may contain credentials or internal endpoints.
                LOGGER.error("Workspace copy failed (%s)", type(exc).__name__)
                self._update(row["path"], CopyState.FAILED, 0, error="Could not copy the file to Cloud. Try again.")

    @contextmanager
    def worker(self) -> Iterator[None]:
        self._stop.clear()
        # The gateway runs one worker per catalog volume. Restarted work resumes
        # from the saved source version or the already verified destination.
        with self._connection() as conn:
            conn.execute("UPDATE copies SET state='queued', received=0 WHERE state IN ('copying', 'verifying')")
        thread = Thread(target=self._run, name="workspace-cloud-copy", daemon=True)
        thread.start()
        try:
            yield
        finally:
            self._stop.set()
            self._wake.set()
            thread.join(timeout=3)
