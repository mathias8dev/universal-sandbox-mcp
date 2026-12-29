"""Independent child MCP. The factory gateway authenticates the application scope."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from threading import Event, Thread
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from mcp_storage.file_manager import register_file_manager
from mcp_storage import EncryptionPolicy, S3, Invalid, Permission, Storage, StorageError, StorageFeature
from mcp_storage.tools import register_storage_tools

SECURITY = {"securitySchemes": [{"type": "oauth2", "scopes": ["factory:use"]}]}

if TYPE_CHECKING:
    from mcp_storage.backup_jobs import BackupPolicy


ROOT = Path("/data/storage")
TOOL_PERMISSIONS = {
    Permission.READ,
    Permission.WRITE,
    Permission.DELETE,
    Permission.SHARE,
}


def create_storage(root: Path, permissions: set[Permission]) -> Storage:
    host = os.environ.get("PUBLIC_HOST", "localhost")
    quota = os.environ.get("MCP_STORAGE_QUOTA_BYTES")
    retention = os.environ.get("MCP_STORAGE_RETENTION_DAYS")
    hybrid = os.environ.get("MCP_STORAGE_HYBRID", "0")
    if hybrid not in {"0", "1"}:
        raise Invalid("MCP_STORAGE_HYBRID must be 0 or 1")
    provider = S3.from_env()
    encryption = EncryptionPolicy.from_env()
    recovery = os.environ.get("MCP_STORAGE_CLOUD_RECOVERY", "1" if provider and hybrid == "0" else "0")
    if recovery not in {"0", "1"} or (
        encryption and "MCP_STORAGE_CLOUD_RECOVERY" in os.environ and recovery != "1"
    ):
        raise Invalid("Invalid cloud recovery configuration")
    options = dict(
        namespace=os.environ.get("MCP_STORAGE_NAMESPACE", host.split(".")[0]),
        s3=provider,
        encryption=encryption,
        cloud_recovery=recovery == "1" or encryption is not None,
        inline_transfer_bytes=int(os.environ.get("MCP_STORAGE_INLINE_BYTES", 1048576)),
        database_url=os.environ.get("MCP_STORAGE_DATABASE_URL"),
        cache_bytes=int(os.environ.get("MCP_STORAGE_CACHE_BYTES", "0")),
        quota_bytes=int(quota) if quota is not None else None,
        retention_days=int(retention) if retention is not None else None,
        hybrid=hybrid == "1",
    )
    # Bootstrap and drain the recovery journal under a private capability.
    # The public registration always receives a separate, restricted instance.
    if (
        options["cloud_recovery"]
        and not {Permission.MANAGE, Permission.WRITE, Permission.READ} <= permissions
    ):
        with closing(Storage(root, permissions=set(Permission), **options)):
            pass
    store = Storage(root, permissions=permissions, **options)
    watch_root = os.getenv("MCP_STORAGE_WATCH_ROOT")
    if watch_root and store.allows(Permission.MANAGE, Permission.READ, Permission.WRITE, Permission.DELETE):
        try:
            if not Path(watch_root).is_absolute():
                raise Invalid("MCP_STORAGE_WATCH_ROOT must be an absolute directory")
            if options["cloud_recovery"]:
                store.jobs.enable_history("outputs")
            store.backups.register_directory("outputs", Path(watch_root))
        except Exception:
            store.close()
            raise
    return store


def tool_features() -> set[StorageFeature]:
    configured = os.environ.get(
        "MCP_STORAGE_FEATURES", "files,transfers,sharing,versioning"
    )
    features = {
        StorageFeature(name.strip()) for name in configured.split(",") if name.strip()
    }
    if features & {StorageFeature.BACKUP, StorageFeature.ADMIN}:
        raise Invalid("Administrative tools require a separate operator registration")
    return features


class ChildStatus(TypedDict):
    message: str
    service: str
    storage_ok: NotRequired[bool]


def create_app(
    root: Path = ROOT, *, store: Storage | None = None, worker_health: Callable[[], bool] | None = None
) -> FastMCP:
    host = os.environ.get("PUBLIC_HOST", "localhost")
    mcp = FastMCP(
        "Example Child MCP",
        host="0.0.0.0",
        port=8000,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[host, "localhost:*", "127.0.0.1:*"],
            allowed_origins=["https://" + host, "https://chatgpt.com"],
        ),
    )
    storage = store if store is not None else create_storage(root, TOOL_PERMISSIONS)
    register_storage_tools(mcp, storage, features=tool_features(), meta=SECURITY)

    if os.environ.get("MCP_STORAGE_EXPLORER") == "1":
        register_file_manager(mcp, meta=SECURITY)

    @mcp.tool(
        meta=SECURITY,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    )
    def ping(message: str = "hello") -> ChildStatus:
        """Return a message from this independently deployed MCP."""
        result: ChildStatus = {"message": message, "service": "example-child", "storage_ok": True}
        if worker_health is not None:
            result["storage_ok"] = worker_health()
        return result

    return mcp


def operator_app(store: Storage) -> FastMCP:
    """Private stdio entrypoint for an operator who controls the container."""
    app = FastMCP("Child storage operator")
    register_storage_tools(app, store, features=StorageFeature)
    # A configured ceiling must still match on the next operator and HTTP restart.
    if "MCP_STORAGE_QUOTA_BYTES" in os.environ:
        app.remove_tool("storage_set_quota")
    register_file_manager(app)
    return app


def configured_backup_policy() -> BackupPolicy:
    try:
        from mcp_storage.backup import BackupOptions
        from mcp_storage.backup_jobs import BackupPolicy
    except ImportError:
        raise Invalid("Install mcp-storage with backup scheduling support") from None

    def number(name: str) -> int | None:
        key = "MCP_STORAGE_BACKUP_" + name
        value = os.environ.get(key)
        try:
            return int(value) if value else None
        except ValueError:
            raise Invalid(key + " must be an integer") from None

    interval = number("INTERVAL_SECONDS")
    if interval is None or interval < 1:
        raise Invalid("Set MCP_STORAGE_BACKUP_INTERVAL_SECONDS to enable backups")
    if not shutil.which("restic"):
        raise Invalid("Install Restic to enable backups")
    if not (
        os.environ.get("RESTIC_REPOSITORY") or os.environ.get("RESTIC_REPOSITORY_FILE")
    ):
        raise Invalid("Configure the Restic repository to enable backups")
    path = os.environ.get("MCP_STORAGE_BACKUP_WORK_DIR")
    retry = number("RETRY_SECONDS")
    return BackupPolicy(
        interval_seconds=interval,
        keep_last=number("KEEP_LAST"),
        verify_interval_seconds=number("VERIFY_INTERVAL_SECONDS"),
        prune_interval_seconds=number("PRUNE_INTERVAL_SECONDS"),
        retry_seconds=300 if retry is None else retry,
        options=BackupOptions(
            work_dir=Path(path) if path else None,
            cache_bytes=number("CACHE_BYTES") or 0,
            max_stage_bytes=number("MAX_STAGE_BYTES"),
            restic_timeout_seconds=number("RESTIC_TIMEOUT_SECONDS"),
        ),
    )


def run_backup_command(command: str) -> int:
    """Entry point for the operator's scheduler inside the running child container."""
    try:
        from mcp_storage.backup_jobs import (
            BackupState,
            backup_status,
            run_backup_if_due,
            run_backup_loop,
        )
    except ImportError:
        print("Install mcp-storage with backup scheduling support.", file=sys.stderr)
        return 2
    try:
        with closing(
            create_storage(
                ROOT, {Permission.MANAGE, Permission.READ, Permission.DELETE}
            )
        ) as store:
            if command == "backup-status":
                status = backup_status(store)
            else:
                policy = configured_backup_policy()
                if command == "backup-worker":
                    logging.basicConfig(level=logging.INFO)
                    run_backup_loop(store, policy)
                    return 0
                status = run_backup_if_due(store, policy)
    except (StorageError, ValueError) as exc:
        print(
            f"Backup command failed ({type(exc).__name__}). Check backup-status and configuration.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(asdict(status)))
    return int(status.state == BackupState.FAILED)


@contextmanager
def watched_folders(store: Storage):
    """Run discovery and the durable queue independently of HTTP sessions."""
    stop = Event()
    heartbeat = {"discovery": time.monotonic(), "transfers": time.monotonic()}
    errors = set()
    workers = []

    def pulse(name):
        heartbeat[name] = time.monotonic()
        errors.discard(name)

    def healthy():
        try:
            status = store.admin.health()
            if not status.get("catalog") or not status.get("provider"):
                return False
            if not status.get("history", True) or not status.get("watches", True):
                return False
            if not workers:
                return True
            if not hasattr(store.backups, "has_errors"):
                # The published SDK only has paginated status.
                after = ""
                while watches := store.backups.list_watches(after=after):
                    if any(w.error for w in watches):
                        return False
                    after = watches[-1].id
            return (
                not errors
                and all(w.is_alive() for w in workers)
                and all(time.monotonic() - v < 60 for v in heartbeat.values())
            )
        except Exception as exc:
            logging.error("Worker status unavailable (%s)", type(exc).__name__)
            return False

    def supervise(name, task):
        while not stop.is_set():
            try:
                task()
            except Exception as exc:
                errors.add(name)
                logging.error("Storage %s unavailable (%s)", name, type(exc).__name__)
                stop.wait(2)

    def discover():
        store.backups.tick()
        pulse("discovery")
        stop.wait(1)

    if not store.backups.providers:
        yield healthy
        return
    workers = [
        Thread(target=supervise, args=("discovery", discover), daemon=True),
        Thread(
            target=supervise,
            args=("transfers", lambda: store.jobs.run_worker(stop, heartbeat=lambda: pulse("transfers"))),
            daemon=True,
        ),
    ]
    for worker in workers:
        worker.start()
    try:
        yield healthy
    finally:
        stop.set()
        for worker in workers:
            worker.join()


@contextmanager
def scheduled_backup_process():
    if "MCP_STORAGE_BACKUP_INTERVAL_SECONDS" not in os.environ:
        yield
        return
    configured_backup_policy()
    def start():
        return subprocess.Popen([sys.executable, __file__, "backup-worker"], start_new_session=True)

    process = start()
    stopped = Event()

    def supervise():
        nonlocal process
        delay = 1
        while not stopped.wait(1):
            if process.poll() is None:
                delay = 1
                continue
            logging.error("Backup scheduler exited with status %s", process.returncode)
            if stopped.wait(delay):
                break
            try:
                process = start()
            except OSError:
                logging.error("Backup scheduler could not restart")
            delay = min(delay * 2, 60)

    monitor = Thread(target=supervise, name="backup-supervisor", daemon=True)
    monitor.start()
    try:
        yield
    finally:
        stopped.set()
        monitor.join()
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


if __name__ == "__main__":
    if sys.argv[1:] == ["operator"]:
        with closing(create_storage(ROOT, set(Permission))) as operator:
            operator_app(operator).run(transport="stdio")
        raise SystemExit(0)
    if len(sys.argv) > 1:
        if len(sys.argv) != 2 or sys.argv[1] not in {
            "backup",
            "backup-status",
            "backup-worker",
        }:
            raise SystemExit("Usage: app.py [operator | backup | backup-status | backup-worker]")
        raise SystemExit(run_backup_command(sys.argv[1]))

    # Keep the maintenance capability private and independent of per-request sessions.
    with (
        closing(create_storage(ROOT, TOOL_PERMISSIONS)) as public,
        closing(
            create_storage(ROOT, set(Permission))
        ) as operator,
    ):
        with operator.admin.periodic_cleanup(), scheduled_backup_process(), watched_folders(operator) as health:
            create_app(store=public,worker_health=health).run(transport="streamable-http")
