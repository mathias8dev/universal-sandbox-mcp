"""Independent child MCP. The factory gateway authenticates the application scope."""

import os
from contextlib import closing
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from mcp_storage import S3, Invalid, Permission, Storage, StorageFeature
from mcp_storage.tools import register_storage_tools

SECURITY = {"securitySchemes": [{"type": "oauth2", "scopes": ["factory:use"]}]}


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


if __name__ == "__main__":
    # Keep the maintenance capability private and independent of per-request sessions.
    with (
        closing(create_storage(ROOT, TOOL_PERMISSIONS)) as public,
        closing(
            create_storage(ROOT, {Permission.MANAGE, Permission.DELETE})
        ) as operator,
    ):
        app = create_app(store=public)
        with operator.admin.periodic_cleanup():
            app.run(transport="streamable-http")
