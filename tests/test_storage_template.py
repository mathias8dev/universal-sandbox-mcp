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
