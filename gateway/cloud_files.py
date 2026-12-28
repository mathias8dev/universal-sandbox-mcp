"""Expose the sandbox owner's Cloud catalog through the storage SDK."""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cloud_catalog import check_legacy_catalog
from mcp.server.fastmcp import FastMCP
from mcp_storage import S3, Permission, Storage, StorageFeature
from mcp_storage.tools import register_storage_tools

LOGGER = logging.getLogger(__name__)
NAMESPACE = "universal-sandbox"


@dataclass(frozen=True)
class CloudFiles:
    root: Path
    storage: Storage


def register_cloud_files(server: FastMCP, root: Path, meta: dict[str, Any]) -> CloudFiles | None:
    try:
        provider = S3.from_env("UNIVERSAL_SANDBOX_B2_")
        if provider is None:
            return None
        check_legacy_catalog(root, provider, NAMESPACE)
        storage = Storage(
            root,
            namespace=NAMESPACE,
            s3=provider,
            cloud_recovery=True,
            permissions={Permission.READ, Permission.WRITE, Permission.DELETE, Permission.MANAGE, Permission.SHARE},
        )
    except Exception as exc:
        # Keep the workspace available. Provider errors can contain private configuration.
        LOGGER.error("Cloud file browser could not open its catalog (%s)", type(exc).__name__)
        return None

    register_storage_tools(server, storage, features=StorageFeature, meta=meta)
    # The gateway image and deployment have no Restic executable or repository.
    # Keep the independent status and watch tools registered.
    for name in ("backup", "list_backups", "restore_backup", "verify_backup"):
        server.remove_tool(f"storage_{name}")
    return CloudFiles(root, storage)
