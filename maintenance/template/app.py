"""Independent child MCP. The factory gateway authenticates the application scope."""
import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from mcp_storage import S3, Permission, Storage
from mcp_storage.tools import register_storage_tools

SECURITY = {"securitySchemes": [{"type": "oauth2", "scopes": ["factory:use"]}]}


def create_app(root: Path = Path("/data/storage")) -> FastMCP:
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
    storage = Storage(
        root,
        namespace=os.environ.get("MCP_STORAGE_NAMESPACE", host.split(".")[0]),
        s3=S3.from_env(),
        database_url=os.environ.get("MCP_STORAGE_DATABASE_URL"),
        cache_bytes=int(os.environ.get("MCP_STORAGE_CACHE_BYTES", "0")),
        permissions={Permission.READ, Permission.WRITE, Permission.DELETE, Permission.SHARE},
    )
    register_storage_tools(mcp, storage, meta=SECURITY)

    @mcp.tool(
        meta=SECURITY,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False),
    )
    def ping(message: str = "hello") -> dict:
        """Return a message from this independently deployed MCP."""
        return {"message": message, "service": "example-child"}

    return mcp


if __name__ == "__main__":
    create_app().run(transport="streamable-http")
