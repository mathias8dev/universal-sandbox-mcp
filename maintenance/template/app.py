"""Example child MCP; external factory gateway enforces per-app OAuth."""
import os
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

host=os.environ.get('PUBLIC_HOST','localhost')
mcp=FastMCP('Example Child MCP',host='0.0.0.0',port=8000,stateless_http=True,json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,allowed_hosts=[host,'localhost:*','127.0.0.1:*'],allowed_origins=['https://'+host,'https://chatgpt.com']))

@mcp.tool(meta={'securitySchemes':[{'type':'oauth2','scopes':['factory:use']}]},annotations=ToolAnnotations(readOnlyHint=True,destructiveHint=False,openWorldHint=False))
def ping(message:str='hello')->dict:
    """Return a message from this independently deployed MCP."""
    return {'message':message,'service':'example-child'}

if __name__=='__main__': mcp.run(transport='streamable-http')
