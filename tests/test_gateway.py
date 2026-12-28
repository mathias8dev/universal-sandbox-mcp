"""Run when gateway requirements are installed; exercises real MCP transport, not Keycloak."""
import importlib.util
import os
import sys
import time
from gzip import decompress
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa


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
async def test_file_explorer_keeps_workspace_and_cloud_separate(monkeypatch, tmp_path, configured, serve_app, local_s3):
    import cloud_catalog
    from mcp_storage import S3

    from gateway import cloud_files

    for key in list(os.environ):
        if key.startswith("UNIVERSAL_SANDBOX_B2_"):
            monkeypatch.delenv(key)
    for key, value in {
        "PUBLIC_BASE_URL": "https://sandbox.example.com",
        "OIDC_ISSUER": "https://auth.example.com/realms/sandbox",
        "OIDC_JWKS_URL": "http://keycloak/certs",
        "OIDC_CLIENT_ID": "sandbox-chatgpt",
        "OIDC_OWNER": "sandbox-owner",
        "ARTIFACT_SIGNING_KEY": "aa" * 32,
        "RUNNER_TOKEN": "test-runner-token",
    }.items():
        monkeypatch.setenv(key, value)

    _, fake_s3 = local_s3
    provider = S3("archive", "us-east-1", "https://s3.example.test", "test", "test")
    monkeypatch.setattr(cloud_catalog, "Operator", fake_s3)
    monkeypatch.setattr(S3, "from_env", lambda *_: provider if configured else None)
    register = cloud_files.register_cloud_files
    watch_id = None

    def test_cloud(server, root, meta):
        nonlocal watch_id
        cloud = register(server, tmp_path / "cloud", meta)
        if cloud is not None:
            cloud.storage.save("cloud-only.txt", b"cloud production")
            source = tmp_path / "watch"
            source.mkdir()
            (source / "episode.txt").write_text("watched production")
            watch_id = cloud.storage.backups.watch(source, "incoming")
        return cloud

    monkeypatch.setattr(cloud_files, "register_cloud_files", test_cloud)
    monkeypatch.setitem(sys.modules, "cloud_files", cloud_files)
    path = Path(__file__).resolve().parents[1] / "gateway/app.py"
    spec = importlib.util.spec_from_file_location("sandbox_file_explorer_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    gate_spec = importlib.util.spec_from_file_location(
        "storage_integration_gate", path.parents[1] / "scripts/check-mcp-integration.py"
    )
    gate = importlib.util.module_from_spec(gate_spec)
    gate_spec.loader.exec_module(gate)

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key = SimpleNamespace(key=private.public_key())
    monkeypatch.setattr(module.VALIDATOR.jwks, "get_signing_key_from_jwt", lambda _: key)
    now = int(time.time())
    claims = {
        "iss": module.ISSUER, "aud": module.RESOURCE, "sub": "owner", "iat": now,
        "exp": now + 60, "typ": "Bearer", "azp": "sandbox-chatgpt",
        "preferred_username": "sandbox-owner", "scope": "sandbox:execute",
    }

    def sign(**changes):
        return jwt.encode({**claims, **changes}, private, algorithm="RS256")

    owner_token = sign()

    async def workspace_call(operation, **arguments):
        assert operation == "list_files"
        assert arguments == {"path": ".", "offset": 0, "limit": 100}
        return {
            "entries": [{"path": "local-only.txt", "name": "local-only.txt", "type": "file", "size": 6}],
            "total": 1,
            "next_offset": 1,
        }

    monkeypatch.setattr(module, "call", workspace_call)
    async with serve_app(module.app) as url, httpx.AsyncClient(
        base_url=url, headers={"Host": "sandbox.example.com"}, timeout=10, trust_env=False,
    ) as client:
        async def rpc(method, params=None, *, token=owner_token, rejected=False):
            headers = {"Accept": "application/json, text/event-stream"}
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            response = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers=headers,
            )
            if rejected:
                assert response.status_code == 401
                return None
            assert response.status_code == 200 and "result" in response.json()
            result = response.json()["result"]
            assert not result.get("isError"), result
            return result

        tools = {t["name"]: t for t in (await rpc("tools/list"))["tools"]}
        assert gate.assert_inventory(list(tools.values()), "sandbox", require_cloud=configured) is configured
        tool = tools["open_file_manager"]
        assert tool["annotations"]["readOnlyHint"]
        assert tool["_meta"]["securitySchemes"] == [{"type": "oauth2", "scopes": ["sandbox:execute"]}]
        uri = tool["_meta"]["ui"]["resourceUri"]
        await rpc("resources/read", {"uri": uri}, token=None, rejected=True)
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
        if configured:
            assert {"list_files", "download_file", "rename_file", "trash_file", "restore_trash", "export_file"} <= set(catalog["actions"])
        else:
            assert not catalog["actions"]
        assert manifest["copies"] == ([{
            "source": "local", "destination": "cloud",
            "submit_tool": "copy_workspace_file_to_cloud", "status_tool": "cloud_copy_status",
        }] if configured else [])
        local = await rpc("tools/call", {"name": "list_files", "arguments": {"limit": 100}})
        assert [f["name"] for f in local["structuredContent"]["entries"]] == ["local-only.txt"]
        if configured:
            cloud = await rpc("tools/call", {"name": "storage_list_files"})
            assert [f["path"] for f in cloud["structuredContent"]["files"]] == ["cloud-only.txt"]
            for token in (None, sign(preferred_username="another-user"), sign(scope="factory:use")):
                await rpc("tools/list", token=token, rejected=True)
                await rpc("tools/call", {"name": "storage_stats"}, token=token, rejected=True)
                await rpc("tools/call", {"name": "storage_set_quota", "arguments": {"limit_bytes": 0}}, token=token, rejected=True)

            async def storage_call(name, **args):
                return (await rpc("tools/call", {"name": f"storage_{name}", "arguments": args}))["structuredContent"]

            assert await storage_call("health") == {"catalog": True, "provider": True, "cloud": True}
            stats = await storage_call("stats")
            assert stats["files"] == 1 and stats["logical_bytes"] == len(b"cloud production")
            assert (await storage_call("get_quota"))["limit_bytes"] is None
            assert (await storage_call("set_quota", limit_bytes=1024))["limit_bytes"] == 1024
            created = await storage_call("write_text", path="notes.txt", text="owner note")
            moved = await storage_call("rename_file", path="notes.txt", destination="note.txt")
            discarded = await storage_call("trash_file", path="note.txt", expected_sha256=moved["sha256"])
            restored = await storage_call("restore_trash", trash_id=discarded["trash_id"])
            assert restored["sha256"] == created["sha256"]
            assert (await storage_call("read_text", path="note.txt"))["text"] == "owner note"
            assert (await storage_call("stats"))["files"] == 2
            assert (await storage_call("list_jobs", limit=1))["result"] == []
            assert (await storage_call("backup_status"))["state"] == "idle"
            assert (await storage_call("watch_status", watch=watch_id))["generation"] == 0
            assert (await storage_call("scan_watch", watch=watch_id, force=True))["result"]
            (job,) = (await storage_call("run_pending_watches", limit=1, timeout=5))["result"]
            assert (await storage_call("job_status", ident=job["id"]))["state"] == "done"
            assert (await storage_call("read_text", path="incoming/episode.txt"))["text"] == "watched production"
            audit = await storage_call("audit_recovery", limit=10)
            assert audit["tree_matches"] and all(not item["issues"] for item in audit["items"])
            copy_tool = tools["copy_workspace_file_to_cloud"]
            assert not copy_tool["annotations"]["readOnlyHint"]
            assert copy_tool["annotations"]["destructiveHint"]
            properties = copy_tool["inputSchema"]["properties"]
            assert {"destination", "policy", "mode"} <= set(properties)
            assert properties["mode"]["default"] == "direct"
            assert tools["cloud_copy_status"]["annotations"]["readOnlyHint"]
            pending = await rpc("tools/call", {"name": "cloud_copy_status", "arguments": {"path": "local-only.txt"}})
            assert pending["structuredContent"] == {"copy": None}
            await rpc("tools/call", {"name": "copy_workspace_file_to_cloud", "arguments": {"path": "local-only.txt"}}, token=None, rejected=True)
        else:
            assert "copy_workspace_file_to_cloud" not in tools
