"""Cloud browsing and separately scoped workspace archive writes."""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cloud_catalog import CloudCatalog
from mcp.server.fastmcp import FastMCP
from mcp_storage import S3, Permission, Storage, StorageError
from mcp_storage.tools import register_storage_tools
from sqlalchemy.exc import SQLAlchemyError

LOGGER = logging.getLogger(__name__)
NAMESPACE = "universal-sandbox"


@dataclass(frozen=True)
class CloudFiles:
    root: Path
    reader: Storage
    writer: Storage
    catalog: CloudCatalog | None = None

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
        reader = Storage(
            root,
            namespace=NAMESPACE,
            s3=provider,
            permissions={Permission.READ},
        )
        writer = Storage(
            root,
            namespace=NAMESPACE,
            s3=provider,
            permissions={Permission.READ, Permission.WRITE, Permission.MANAGE},
        )
        catalog = CloudCatalog(root, provider, NAMESPACE)
    except (StorageError, ValueError, OSError, SQLAlchemyError) as exc:
        # Keep the workspace available. Provider errors can contain private configuration.
        if reader is not None:
            reader.close()
        if writer is not None:
            writer.close()
        LOGGER.error("Cloud file browser could not open its catalog (%s)", type(exc).__name__)
        return None

    register_storage_tools(server, reader, meta=meta)
    return CloudFiles(root, reader, writer, catalog)
