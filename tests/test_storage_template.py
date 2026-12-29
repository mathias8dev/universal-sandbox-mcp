"""Exercise the template through the same protocol as its clients."""

import asyncio
import os

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp_storage import Invalid

from maintenance.template.app import create_app


@pytest.fixture(autouse=True)
def isolated_host(monkeypatch):
    for key in list(os.environ):
        if key.startswith("MCP_STORAGE_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("PUBLIC_HOST", "mcp-first.example.org")


def test_storage_survives_restart_and_stays_with_its_host(tmp_path, monkeypatch):
    async def scenario():
        async with create_connected_server_and_client_session(
            create_app(tmp_path)
        ) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert {
                "ping",
                "storage_save_file",
                "storage_download_file",
                "storage_delete_file",
            } <= tools.keys()
            assert {
                "storage_prepare_upload",
                "storage_transfer_status",
                "storage_restore_trash",
            } <= tools.keys()
            assert (
                not {
                    "storage_share_file",
                    "storage_empty_trash",
                    "storage_backup",
                    "storage_cleanup",
                    "storage_stats",
                    "storage_import_url",
                    "storage_sign_upload_part",
                    "storage_list_jobs",
                    "storage_run_pending_jobs",
                    "storage_watch_status",
                    "storage_verify_backup",
                }
                & tools.keys()
            )
            for tool in tools.values():
                assert tool.meta["securitySchemes"] == [
                    {"type": "oauth2", "scopes": ["factory:use"]}
                ]
            created = await client.call_tool(
                "storage_save_file", {"path": "demo", "data_base64": "YQ=="}
            )
            assert created.structuredContent["size"] == 1
            updated = await client.call_tool(
                "storage_write_text",
                {
                    "path": "demo",
                    "text": "edited",
                    "expected_sha256": created.structuredContent["sha256"],
                },
            )
            assert updated.structuredContent["size"] == 6
        async with create_connected_server_and_client_session(
            create_app(tmp_path)
        ) as client:
            received = await client.call_tool("storage_download_file", {"path": "demo"})
            assert received.structuredContent["data_base64"] == "ZWRpdGVk"
            versions = await client.call_tool("storage_list_versions", {"path": "demo"})
            assert versions.structuredContent["entries"][0]["file"]["size"] == 1
        monkeypatch.setenv("PUBLIC_HOST", "mcp-second.example.org")
        async with create_connected_server_and_client_session(
            create_app(tmp_path)
        ) as client:
            assert (
                await client.call_tool("storage_file_info", {"path": "demo"})
            ).isError

    asyncio.run(scenario())


def test_incomplete_cloud_settings_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_STORAGE_B2_BUCKET_NAME", "test-bucket")
    with pytest.raises(Invalid):
        create_app(tmp_path)


def test_features_and_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_STORAGE_FEATURES", "files,directories")
    monkeypatch.setenv("MCP_STORAGE_QUOTA_BYTES", "1")

    async def scenario():
        async with create_connected_server_and_client_session(
            create_app(tmp_path)
        ) as client:
            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert "storage_create_directory" in tools
            assert "storage_prepare_upload" not in tools
            assert (
                await client.call_tool(
                    "storage_write_text", {"path": "doc", "text": "ab"}
                )
            ).isError
            assert not (
                await client.call_tool(
                    "storage_write_text", {"path": "doc", "text": "a"}
                )
            ).isError

    asyncio.run(scenario())


@pytest.mark.parametrize("features", ["admin", "backup", "files,admin"])
def test_operator_actions_are_private(tmp_path, monkeypatch, features):
    monkeypatch.setenv("MCP_STORAGE_FEATURES", features)
    with pytest.raises(Invalid):
        create_app(tmp_path)


def test_cloud_tool_discovery_with_isolated_provider(tmp_path, monkeypatch, local_s3):
    settings = {
        "BUCKET_NAME": "test-bucket",
        "REGION": "test-region",
        "ENDPOINT": "https://s3.example.org",
        "KEY_ID": "test",
        "APPLICATION_KEY": "test",
    }
    for key, value in settings.items():
        monkeypatch.setenv("MCP_STORAGE_B2_" + key, value)
    monkeypatch.setenv("MCP_STORAGE_HYBRID", "1")
    monkeypatch.setenv("MCP_STORAGE_FEATURES", "transfers,sharing,lifecycle")

    async def scenario():
        async with create_connected_server_and_client_session(
            create_app(tmp_path)
        ) as client:
            tools = {tool.name for tool in (await client.list_tools()).tools}
            assert {
                "storage_sign_upload_part",
                "storage_revoke_share",
                "storage_offload_file",
                "storage_evict_files",
            } <= tools
            assert (
                not {"storage_cleanup", "storage_compress_file", "storage_backup"}
                & tools
            )

    asyncio.run(scenario())


def test_independent_child_cold_recovery_with_private_operator(tmp_path, monkeypatch, local_s3):
    from contextlib import closing
    from maintenance.template.app import TOOL_PERMISSIONS, create_storage, operator_app
    from mcp_storage import Permission

    for key, value in {
        "BUCKET_NAME": "test-bucket", "REGION": "test-region",
        "ENDPOINT": "https://s3.example.org", "KEY_ID": "test", "APPLICATION_KEY": "test",
    }.items():
        monkeypatch.setenv("MCP_STORAGE_B2_" + key, value)
    with closing(create_storage(tmp_path / "source", TOOL_PERMISSIONS)) as child:
        child.save("file", b"child")
        assert not child.allows(Permission.MANAGE)
    with closing(create_storage(tmp_path / "recreated", set(Permission))) as operator:
        assert operator.read("file") == b"child"
        names = {t.name for t in asyncio.run(operator_app(operator).list_tools())}
        assert {"storage_stats", "storage_backup_status", "storage_open_file_manager"} <= names


def test_private_scheduler_restarts_failed_child(monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from maintenance.template import app

    restarted = Event()
    starts = []
    signals = []
    monkeypatch.setenv("MCP_STORAGE_BACKUP_INTERVAL_SECONDS", "1")
    monkeypatch.setattr(app, "configured_backup_policy", lambda: None)
    def spawn(args, start_new_session):
        assert args[-1] == "backup-worker" and start_new_session
        starts.append(args)
        code = 1 if len(starts) == 1 else None
        if code is None:
            restarted.set()
        return SimpleNamespace(pid=len(starts), returncode=code, poll=lambda:code, wait=lambda timeout:0)
    monkeypatch.setattr(app.subprocess,"Popen",spawn)
    monkeypatch.setattr(app.os,"killpg",lambda pid,sig:signals.append(pid))
    with app.scheduled_backup_process():
        assert restarted.wait(5)
    assert len(starts)==2 and signals==[2]


def test_child_operator_watches_authorized_output_directory_without_gateway(tmp_path,monkeypatch):
    from contextlib import closing
    from mcp_storage import Permission
    from maintenance.template.app import TOOL_PERMISSIONS, create_storage, operator_app, watched_folders

    root = tmp_path / "outputs"
    root.mkdir()
    (root / "clip").write_bytes(b"data")
    monkeypatch.setenv("MCP_STORAGE_WATCH_ROOT",str(root))
    with closing(create_storage(tmp_path / "sdk",TOOL_PERMISSIONS)) as public, closing(
        create_storage(tmp_path / "sdk",set(Permission))
    ) as operator:
        public_names = {tool.name for tool in asyncio.run(create_app(store=public).list_tools())}
        assert "storage_watch_folder" not in public_names
        async def run():
            async with create_connected_server_and_client_session(operator_app(operator)) as client:
                registration = await client.call_tool("storage_watch_folder",{
                    "source":"","destination":"library","policy":"latest_only"
                })
                assert not registration.isError
                assert registration.structuredContent["provider"] == "outputs"
                assert str(tmp_path) not in str(registration)
                async with asyncio.timeout(12):
                    while not public.exists("library/clip"):
                        await asyncio.sleep(.1)
                assert public.read("library/clip") == b"data"
        with watched_folders(operator):
            asyncio.run(run())


def test_factory_fixed_quota_cannot_be_overridden_by_operator(tmp_path, monkeypatch):
    from contextlib import closing
    from maintenance.template.app import create_storage, operator_app, Permission, TOOL_PERMISSIONS

    monkeypatch.setenv("MCP_STORAGE_QUOTA_BYTES", "500")
    with closing(create_storage(tmp_path, set(Permission))) as s:
        tools = {t.name for t in operator_app(s)._tool_manager.list_tools()}
        assert "storage_get_quota" in tools and "storage_set_quota" not in tools
    with closing(create_storage(tmp_path, TOOL_PERMISSIONS)) as s:
        s.save("first", b"data")
    monkeypatch.delenv("MCP_STORAGE_QUOTA_BYTES")
    with closing(create_storage(tmp_path, set(Permission))) as s:
        assert "storage_set_quota" in {t.name for t in operator_app(s)._tool_manager.list_tools()}
        s.admin.set_quota(600)
    with closing(create_storage(tmp_path, set(Permission))) as s:
        assert s.admin.quota().limit_bytes == 600


def test_child_ping_reports_failed_watch_without_paths(tmp_path, monkeypatch):
    from maintenance.template.app import create_storage, Permission, TOOL_PERMISSIONS, watched_folders
    from contextlib import closing

    folder = tmp_path / "outputs"
    folder.mkdir()
    monkeypatch.setenv("MCP_STORAGE_WATCH_ROOT", str(folder))

    async def scenario():
        with (
            closing(create_storage(tmp_path / "store", set(Permission))) as s,
            closing(create_storage(tmp_path / "store", TOOL_PERMISSIONS)) as public,
        ):
            s.backups.watch_folder("", "movies")
            folder.rename(tmp_path / "moved")
            s.backups.tick()
            with watched_folders(s) as health:
                app = create_app(store=public, worker_health=health)
                async with create_connected_server_and_client_session(app) as client:
                    tool = next(t for t in (await client.list_tools()).tools if t.name == "ping")
                    assert tool.outputSchema["properties"]["storage_ok"]["type"] == "boolean"
                    reply = await client.call_tool("ping", {})
                    assert not reply.isError, reply.content
                    ping = reply.structuredContent
                    assert ping["storage_ok"] is False
                    assert str(folder) not in str(ping)

    asyncio.run(scenario())


def test_factory_rebuild_recovers_quota_without_host_setting(tmp_path, monkeypatch, local_s3):
    from contextlib import closing
    from maintenance.template.app import TOOL_PERMISSIONS, create_storage
    from mcp_storage import Conflict, Permission, QuotaExceeded

    for key, value in {
        "BUCKET_NAME": "test-bucket",
        "REGION": "test-region",
        "ENDPOINT": "https://s3.example.org",
        "KEY_ID": "test",
        "APPLICATION_KEY": "test",
    }.items():
        monkeypatch.setenv("MCP_STORAGE_B2_" + key, value)
    monkeypatch.setenv("MCP_STORAGE_QUOTA_BYTES", "5")
    with closing(create_storage(tmp_path / "before", TOOL_PERMISSIONS)) as child:
        child.save("file", b"child")
    monkeypatch.setenv("MCP_STORAGE_QUOTA_BYTES", "6")
    with pytest.raises(Conflict), closing(create_storage(tmp_path / "conflict", set(Permission))):
        pass
    monkeypatch.delenv("MCP_STORAGE_QUOTA_BYTES")
    with closing(create_storage(tmp_path / "after", TOOL_PERMISSIONS)) as child:
        assert child.read("file") == b"child"
        with pytest.raises(QuotaExceeded):
            child.save("extra", b"x")
    with closing(create_storage(tmp_path / "after", set(Permission))) as operator:
        assert operator.admin.quota().limit_bytes == 5
        operator.admin.set_quota(6)
    with closing(create_storage(tmp_path / "new", TOOL_PERMISSIONS)) as child:
        child.save("extra", b"x")
        assert child.read("file") == b"child"
