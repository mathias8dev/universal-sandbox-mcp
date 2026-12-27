"""Run when gateway requirements are installed; exercises real MCP transport, not Keycloak."""
import importlib.util
import os
import sys
from gzip import decompress
from importlib.resources import files
from pathlib import Path
import httpx
import pytest


@pytest.mark.anyio
async def test_gateway_protocol(monkeypatch, serve_app):
    pytest.importorskip('mcp.server.fastmcp')
    for key,value in {'PUBLIC_BASE_URL':'https://sandbox.example.com','OIDC_ISSUER':'https://auth.example.com/realms/sandbox','OIDC_JWKS_URL':'http://keycloak/certs','ARTIFACT_SIGNING_KEY':'aa'*32,'RUNNER_TOKEN':'test-runner-token'}.items():
        monkeypatch.setenv(key,value)
    file=Path(__file__).resolve().parents[1]/'gateway/app.py'
    spec=importlib.util.spec_from_file_location('sandbox_gateway_test',file)
    module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    monkeypatch.setattr(module.VALIDATOR,'validate',lambda token:{'sub':'owner'})
    async def fake_call(operation,**args):return {'operation':operation,'command':args.get('command'),'stdout':{'data':'sandbox-ok'}}
    monkeypatch.setattr(module,'call',fake_call)
    async with serve_app(module.app) as url, httpx.AsyncClient(
        base_url=url, headers={"Host": "sandbox.example.com"}, timeout=10, trust_env=False,
    ) as client:
        init={'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-06-18','capabilities':{},'clientInfo':{'name':'tests','version':'1'}}}
        headers={'Accept':'application/json, text/event-stream','MCP-Protocol-Version':'2025-06-18'}
        unauth=await client.post('/mcp',json=init,headers=headers)
        assert unauth.status_code==401 and 'resource_metadata' in unauth.headers['www-authenticate']
        headers['Authorization']='Bearer mocked-test-token'
        response=await client.post('/mcp',json=init,headers=headers)
        assert response.status_code==200 and 'result' in response.json(),response.text
        response=await client.post('/mcp',json={'jsonrpc':'2.0','id':2,'method':'tools/list'},headers=headers)
        assert 'execute_command' in [t['name'] for t in response.json()['result']['tools']]
        response=await client.post('/mcp',json={'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'execute_command','arguments':{'command':'printf sandbox-ok'}}},headers=headers)
        assert 'sandbox-ok' in response.text and not response.json()['result'].get('isError'),response.text


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.anyio
async def test_file_explorer_keeps_workspace_and_cloud_separate(monkeypatch, tmp_path, configured, serve_app):
    from mcp_storage import Permission, Storage, StorageFeature
    from mcp_storage.tools import register_storage_tools

    from gateway import cloud_files

    for key in list(os.environ):
        if key.startswith("UNIVERSAL_SANDBOX_B2_"):
            monkeypatch.delenv(key)
    for key, value in {
        "PUBLIC_BASE_URL": "https://sandbox.example.com",
        "OIDC_ISSUER": "https://auth.example.com/realms/sandbox",
        "OIDC_JWKS_URL": "http://keycloak/certs",
        "ARTIFACT_SIGNING_KEY": "aa" * 32,
        "RUNNER_TOKEN": "test-runner-token",
    }.items():
        monkeypatch.setenv(key, value)

    def test_cloud(server, root, meta):
        if not configured:
            return None
        # The gateway contract can be tested using the SDK's real catalog without a
        # network provider. The SDK covers the same API on a disposable S3 server.
        cloud_root = tmp_path / "cloud"
        writer = Storage(cloud_root, namespace="universal-sandbox")
        writer.save("cloud-only.txt", b"cloud production")
        reader = Storage(cloud_root, namespace="universal-sandbox", permissions={Permission.READ})
        register_storage_tools(server, reader, features={StorageFeature.FILES, StorageFeature.VERSIONING}, meta=meta)
        return cloud_files.CloudFiles(cloud_root, reader, writer)

    monkeypatch.setattr(cloud_files, "register_cloud_files", test_cloud)
    monkeypatch.setitem(sys.modules, "cloud_files", cloud_files)
    path = Path(__file__).resolve().parents[1] / "gateway/app.py"
    spec = importlib.util.spec_from_file_location("sandbox_file_explorer_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.VALIDATOR, "validate", lambda token: {"sub": "owner"})

    async def workspace_call(operation, **arguments):
        assert operation == "list_files"
        assert arguments == {"path": ".", "offset": 0, "limit": 100}
        return {
            "entries": [{"path": "local-only.txt", "name": "local-only.txt", "type": "file", "size": 6}],
            "total": 1,
            "next_offset": 1,
        }

    monkeypatch.setattr(module, "call", workspace_call)
    headers = {"Accept": "application/json, text/event-stream", "Authorization": "Bearer test"}
    async with serve_app(module.app) as url, httpx.AsyncClient(
        base_url=url, headers={"Host": "sandbox.example.com"}, timeout=10, trust_env=False,
    ) as client:
        async def rpc(method, params=None, *, auth=True):
            response = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers=headers if auth else {"Accept": headers["Accept"]},
            )
            if not auth:
                assert response.status_code == 401
                return None
            assert response.status_code == 200 and "result" in response.json()
            result = response.json()["result"]
            assert not result.get("isError"), result
            return result

        tools = {t["name"]: t for t in (await rpc("tools/list"))["tools"]}
        tool = tools["open_file_manager"]
        assert tool["annotations"]["readOnlyHint"]
        assert tool["_meta"]["securitySchemes"] == [{"type": "oauth2", "scopes": ["sandbox:execute"]}]
        uri = tool["_meta"]["ui"]["resourceUri"]
        await rpc("resources/read", {"uri": uri}, auth=False)
        resource = (await rpc("resources/read", {"uri": uri}))["contents"][0]
        assert resource["mimeType"] == "text/html;profile=mcp-app"
        assert resource["text"] == decompress(
            files("mcp_storage").joinpath("file-manager.html.gz").read_bytes()
        ).decode()

        manifest = (await rpc("tools/call", {"name": "open_file_manager"}))["structuredContent"]
        workspace, catalog = manifest["sources"]
        assert workspace == {
            "id": "local", "label": "Local", "root_label": "/workspace", "kind": "files",
            "available": True, "list_tool": "list_files", "read_tool": "read_file",
            "download_tool": "publish_artifact", "download_args": {"ttl_seconds": 300, "mode": "https"},
        }
        assert catalog["id"] == "cloud" and catalog["available"] is configured
        assert set(catalog["actions"]) == ({"list_files", "file_info", "download_file", "read_text", "list_trash", "list_versions"} if configured else set())
        assert manifest["copies"] == ([{
            "source": "local", "destination": "cloud",
            "submit_tool": "copy_workspace_file_to_cloud", "status_tool": "cloud_copy_status",
        }] if configured else [])
        local = await rpc("tools/call", {"name": "list_files", "arguments": {"limit": 100}})
        assert [f["name"] for f in local["structuredContent"]["entries"]] == ["local-only.txt"]
        if configured:
            cloud = await rpc("tools/call", {"name": "storage_list_files"})
            assert [f["path"] for f in cloud["structuredContent"]["files"]] == ["cloud-only.txt"]
            assert "storage_save_file" not in tools
            copy_tool = tools["copy_workspace_file_to_cloud"]
            assert not copy_tool["annotations"]["readOnlyHint"]
            assert copy_tool["annotations"]["destructiveHint"]
            properties = copy_tool["inputSchema"]["properties"]
            assert {"destination", "policy", "mode"} <= set(properties)
            assert properties["mode"]["default"] == "direct"
            assert tools["cloud_copy_status"]["annotations"]["readOnlyHint"]
            pending = await rpc("tools/call", {"name": "cloud_copy_status", "arguments": {"path": "local-only.txt"}})
            assert pending["structuredContent"] == {"copy": None}
            await rpc("tools/call", {"name": "copy_workspace_file_to_cloud", "arguments": {"path": "local-only.txt"}}, auth=False)
        else:
            assert "copy_workspace_file_to_cloud" not in tools
