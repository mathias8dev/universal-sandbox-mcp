"""Independent child MCP. The factory gateway authenticates the application scope."""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from mcp_storage import S3, Invalid, Permission, Storage, StorageError, StorageFeature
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
    return Storage(
        root,
        namespace=os.environ.get("MCP_STORAGE_NAMESPACE", host.split(".")[0]),
        s3=S3.from_env(),
        database_url=os.environ.get("MCP_STORAGE_DATABASE_URL"),
        cache_bytes=int(os.environ.get("MCP_STORAGE_CACHE_BYTES", "0")),
        quota_bytes=int(quota) if quota is not None else None,
        retention_days=int(retention) if retention is not None else None,
        hybrid=hybrid == "1",
        permissions=permissions,
    )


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


def create_app(root: Path = ROOT, *, store: Storage | None = None) -> FastMCP:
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

    @mcp.tool(
        meta=SECURITY,
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, openWorldHint=False
        ),
    )
    def ping(message: str = "hello") -> dict:
        """Return a message from this independently deployed MCP."""
        return {"message": message, "service": "example-child"}

    return mcp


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
def scheduled_backup_process():
    if "MCP_STORAGE_BACKUP_INTERVAL_SECONDS" not in os.environ:
        yield
        return
    configured_backup_policy()
    process = subprocess.Popen(
        [sys.executable, __file__, "backup-worker"],
        start_new_session=True,
    )
    try:
        yield
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        if len(sys.argv) != 2 or sys.argv[1] not in {
            "backup",
            "backup-status",
            "backup-worker",
        }:
            raise SystemExit("Usage: app.py [backup | backup-status]")
        raise SystemExit(run_backup_command(sys.argv[1]))

    # Keep the maintenance capability private and independent of per-request sessions.
    with (
        closing(create_storage(ROOT, TOOL_PERMISSIONS)) as public,
        closing(
            create_storage(ROOT, {Permission.MANAGE, Permission.DELETE})
        ) as operator,
    ):
        app = create_app(store=public)
        with operator.admin.periodic_cleanup(), scheduled_backup_process():
            app.run(transport="streamable-http")
