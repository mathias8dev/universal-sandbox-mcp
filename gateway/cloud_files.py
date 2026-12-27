"""Cloud browsing and separately scoped workspace archive writes."""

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
    reader: Storage
    writer: Storage
    def close(self) -> None:
        self.reader.close()
        self.writer.close()


def register_cloud_files(server: FastMCP, root: Path, meta: dict[str, Any]) -> CloudFiles | None:
    reader = None
    writer = None
    try:
        provider = S3.from_env("UNIVERSAL_SANDBOX_B2_")
        if provider is None:
            return None
        check_legacy_catalog(root, provider, NAMESPACE)
        writer = Storage(
            root,
            namespace=NAMESPACE,
            s3=provider,
            cloud_recovery=True,
            permissions={Permission.READ, Permission.WRITE, Permission.MANAGE, Permission.DELETE},
        )
        reader = Storage(
            root,
            namespace=NAMESPACE,
            s3=provider,
            cloud_recovery=True,
            permissions={Permission.READ},
        )
    except Exception as exc:
        # Keep the workspace available. Provider errors can contain private configuration.
        LOGGER.error("Cloud file browser could not open its catalog (%s)", type(exc).__name__)
    else:
        register_storage_tools(
            server, reader, features={StorageFeature.FILES, StorageFeature.VERSIONING}, meta=meta
        )
        return CloudFiles(root, reader, writer)
    if reader is not None:
        reader.close()
    if writer is not None:
        writer.close()
    return None
