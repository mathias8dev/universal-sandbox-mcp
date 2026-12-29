"""Run when gateway requirements are installed; exercises real MCP transport, not Keycloak."""
import importlib.util
import asyncio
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
        assert all(t["inputSchema"].get("additionalProperties") is False for t in response.json()["result"]["tools"])
        invalid=await client.post('/mcp',json={'jsonrpc':'2.0','id':10,'method':'tools/call','params':{'name':'list_files','arguments':{'limt':10}}},headers=headers)
        assert invalid.json()["result"]["isError"]
        response=await client.post('/mcp',json={'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'execute_command','arguments':{'command':'printf sandbox-ok'}}},headers=headers)
        assert 'sandbox-ok' in response.text and not response.json()['result'].get('isError'),response.text


@pytest.mark.parametrize("configured,encrypted", [(False, False), (True, False), (True, True)])
@pytest.mark.anyio
async def test_file_explorer_keeps_workspace_and_cloud_separate(monkeypatch, tmp_path, configured, encrypted, serve_app, local_s3):
    import cloud_catalog
    from mcp_storage import S3

    from gateway import cloud_files

    for key in list(os.environ):
        if key.startswith(("UNIVERSAL_SANDBOX_B2_", "UNIVERSAL_SANDBOX_STORAGE_KEYRING")):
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

    if encrypted:
        import base64
        import json
        monkeypatch.setenv("UNIVERSAL_SANDBOX_STORAGE_KEYRING", json.dumps({
            "active": "test", "keys": {"test": base64.b64encode(os.urandom(32)).decode()},
        }))
    _, fake_s3 = local_s3
    provider = S3("archive", "us-east-1", "https://s3.example.test", "test", "test")
    monkeypatch.setattr(cloud_catalog, "Operator", fake_s3)
    monkeypatch.setattr(S3, "from_env", lambda *_: provider if configured else None)
    register = cloud_files.register_cloud_files
    from runner import app as runner_app
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    monkeypatch.setattr(runner_app.core, "ROOT", workspace_dir)
    monkeypatch.setattr(runner_app, "RUNNER_TOKEN", "test-runner-token")
    source = workspace_dir / "watch"
    source.mkdir()
    (source / "episode.txt").write_text("watched production")
    (source / "ignore.tmp").touch()
    if not encrypted:
        (source / "empty").mkdir()

    fail_first = configured and not encrypted
    if fail_first:
        monkeypatch.setenv("UNIVERSAL_SANDBOX_B2_BUCKET_NAME","test")
    def test_cloud(server, root, meta, runner):
        nonlocal fail_first
        if fail_first:
            fail_first = False
            raise OSError("Temporary storage outage")
        cloud = register(server, tmp_path / "cloud", meta, runner)
        if cloud is not None:
            cloud.storage.save("cloud-only.txt", b"cloud production")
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
    async with serve_app(runner_app.app) as runner_url, serve_app(module.app) as url, httpx.AsyncClient(
        base_url=url, headers={"Host": "sandbox.example.com"}, timeout=10, trust_env=False,
    ) as client:
        module.WORKSPACE.base = runner_url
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

        if configured and not encrypted:
            assert (await client.get("/health")).status_code == 503
            assert (await client.get("/live")).status_code == 200
            assert not any(t.name.startswith("storage_") for t in await module.mcp.list_tools())
            async with asyncio.timeout(12):
                while module.CLOUD_COPIES is None:
                    await asyncio.sleep(.1)
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/live")).status_code == 200
        if configured:
            def unavailable():
                raise OSError("Private provider details")
            with monkeypatch.context() as change:
                change.setattr(module.CLOUD_STORAGE.storage.admin, "health", unavailable)
                response = await client.get("/health")
                assert response.status_code == 503 and "Private provider details" not in response.text
                assert (await client.get("/live")).status_code == 200
            with monkeypatch.context() as change:
                change.setattr(module.CLOUD_STORAGE.storage.admin, "health",
                               lambda: {"watches": False, "history": False})
                status = (await client.get("/health")).json()["storage"]
                assert status["degraded"] and status["watch_errors"] and not status["history_ok"]
                change.setattr(module.WORKSPACE, "compatible", lambda: False)
                assert (await client.get("/health")).status_code == 503
                assert (await client.get("/live")).status_code == 200
        tools = {t["name"]: t for t in (await rpc("tools/list"))["tools"]}
        assert gate.assert_inventory(list(tools.values()), "sandbox", require_cloud=configured, encrypted=encrypted) is configured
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
            assert {"list_files", "download_file", "rename_file", "trash_file", "restore_trash"} <= set(catalog["actions"])
            assert ("export_file" in catalog["actions"]) != encrypted
        else:
            assert not catalog["actions"]
        assert manifest["copies"] == ([{
            "source": "local", "destination": "cloud",
            "submit_tool": "copy_workspace_file_to_cloud", "status_tool": "cloud_copy_status",
            "restore_tool": "restore_cloud_file_to_workspace", "release_tool": "release_workspace_file", "options": True,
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
            before_watch = await storage_call("transfer_diagnostics")
            watch = await storage_call("watch_folder", source="watch",destination="incoming",
                                       policy="versioned", delete_remote=True, exclude=["**/*.tmp"])
            watch_id = watch["id"]
            assert watch["source"] == "watch" and watch["provider"] == "workspace"
            assert (await storage_call("list_watches"))["result"][0]["id"] == watch_id
            assert tools["storage_scan_watch"]["inputSchema"]["additionalProperties"] is False
            if encrypted:
                # Reproduce a completed file from a previous pass. Resuming
                # must still discover an empty folder created while paused.
                async with asyncio.timeout(10):
                    while True:
                        previous = await storage_call("watch_status", watch=watch_id)
                        assert not previous["error"], previous
                        if previous["counts"].get("done") and previous["next_at"]:
                            break
                        await asyncio.sleep(.1)
            assert (await storage_call("pause_watch", watch=watch_id))["paused"]
            if encrypted:
                (source / "empty").mkdir()
            updated = await storage_call("update_watch", watch=watch_id, policy="latest_only",interval_seconds=1)
            assert updated["policy"] == "latest_only"
            await storage_call("resume_watch", watch=watch_id)
            async with asyncio.timeout(10):
                while True:
                    status = await storage_call("watch_status", watch=watch_id)
                    assert not status["error"], status
                    # A completed file can predate the pause. Wait for the
                    # new discovery pass and the transfer independently.
                    if (status["generation"] > updated["generation"]
                            and not status["scanning"] and status["next_at"] > 0
                            and status["counts"].get("done")):
                        break
                    await asyncio.sleep(0.1)
            assert (await storage_call("read_text", path="incoming/episode.txt"))["text"] == "watched production"
            after_watch = await storage_call("transfer_diagnostics")
            for counter in ("range_source_bytes", "verified_bytes"):
                assert after_watch[counter] - before_watch[counter] >= len(b"watched production")
            tree = (await storage_call("tree"))["paths"]
            assert "incoming/empty/" in tree and "incoming/ignore.tmp" not in tree
            watched = (await rpc("tools/call", {"name":"cloud_copy_status",
                "arguments":{"path":"watch/episode.txt"}}))["structuredContent"]["copy"]
            assert watched and watched["current"] and watched["path"]=="incoming/episode.txt"
            await rpc("tools/call", {"name":"release_workspace_file",
                "arguments":{"path":"watch/episode.txt","expected_sha256":watched["sha256"]}})
            assert not (source / "episode.txt").exists()
            await storage_call("scan_watch",watch=watch_id,force=True)
            assert (await storage_call("read_text", path="incoming/episode.txt"))["text"]=="watched production"
            await storage_call("unwatch", watch=watch_id)
            job = (await rpc("tools/call", {"name":"restore_cloud_file_to_workspace",
                "arguments":{"path":"incoming/episode.txt","destination":"restored/episode.txt"}}))["structuredContent"]
            async with asyncio.timeout(10):
                while (await storage_call("job_status",ident=job["id"]))["state"] != "done":
                    await asyncio.sleep(0.1)
            assert (await storage_call("job_status",ident=job["id"]))["destination"]=="restored/episode.txt"
            original = workspace_dir / "restored/episode.txt"
            assert original.read_text() == "watched production"
            async def invoke(name, **args):
                return (await rpc("tools/call", {"name": name, "arguments": args}))["structuredContent"]
            source_path = "restored/episode.txt"
            target = "library/episode.txt"
            await invoke("copy_workspace_file_to_cloud", path=source_path, destination=target, policy="versioned")
            async with asyncio.timeout(10):
                while True:
                    receipt = (await invoke("cloud_copy_status", path=source_path))["copy"]
                    assert receipt["state"] not in ("failed", "cancelled"), receipt
                    if receipt["state"] == "copied":
                        break
                    await asyncio.sleep(.1)
            assert receipt["current"] is True and receipt["job_id"]
            sha = (await storage_call("verify_integrity", path=target))["sha256"]
            assert sha == receipt["sha256"]
            assert (await invoke("release_workspace_file", path=source_path, expected_sha256=sha))["released"]
            assert not original.exists()
            assert (await invoke("cloud_copy_status", path=source_path))["copy"]["current"] is False
            restore = await invoke("restore_cloud_file_to_workspace", path=target, destination=source_path, expected_sha256=sha)
            async with asyncio.timeout(10):
                while (await storage_call("job_status",ident=restore["id"]))["state"] != "done":
                    await asyncio.sleep(.1)
            assert original.read_text() == "watched production"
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


def test_readme_covers_the_cloud_inventory_and_factory_pins_same_sdk():
    import runpy
    root = Path(__file__).resolve().parents[1]
    contract = runpy.run_path(str(root / "scripts/check-mcp-integration.py"))
    manual = (root / "README.md").read_text()
    for name in contract["SANDBOX_CLOUD_READ"] | contract["SANDBOX_CLOUD_WRITE"]:
        assert f"`{name}`" in manual
    def pin(relative):
        sdk, = [line for line in (root / relative).read_text().splitlines() if line.startswith("mcp-storage")]
        assert "encryption" in sdk and "#sha256=" in sdk
        return sdk.partition(" @ ")[2]
    assert pin("gateway/requirements.txt") == pin("maintenance/template/requirements.txt")
