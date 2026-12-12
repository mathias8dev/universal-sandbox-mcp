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
        async with create_connected_server_and_client_session(create_app(tmp_path)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert {"ping", "save_file", "download_file", "delete_file"} <= tools.keys()
            assert "share_file" not in tools
            for tool in tools.values():
                assert tool.meta["securitySchemes"] == [{"type": "oauth2", "scopes": ["factory:use"]}]
            created = await client.call_tool("save_file", {"path": "demo", "data_base64": "YQ=="})
            assert created.structuredContent["size"] == 1
        async with create_connected_server_and_client_session(create_app(tmp_path)) as client:
            received = await client.call_tool("download_file", {"path": "demo"})
            assert received.structuredContent["data_base64"] == "YQ=="
        monkeypatch.setenv("PUBLIC_HOST", "mcp-second.example.org")
        async with create_connected_server_and_client_session(create_app(tmp_path)) as client:
            assert (await client.call_tool("file_info", {"path": "demo"})).isError

    asyncio.run(scenario())


def test_incomplete_cloud_settings_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("MCP_STORAGE_B2_BUCKET_NAME", "test-bucket")
    with pytest.raises(Invalid):
        create_app(tmp_path)
