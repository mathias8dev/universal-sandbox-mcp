import asyncio
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import opendal
import pytest
import uvicorn

BASE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BASE / "runner"), str(BASE / "gateway")]


@pytest.fixture
def local_s3(tmp_path, monkeypatch):
    remote = tmp_path / "bucket"
    operator = opendal.Operator

    def fake_s3(scheme, **options):
        if scheme == "s3":
            root = remote / options["root"]
            root.mkdir(parents=True, exist_ok=True)
            return operator("fs", root=str(root))
        return operator(scheme, **options)

    monkeypatch.setattr(opendal, "Operator", fake_s3)
    return remote, fake_s3


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def serve_app():
    @asynccontextmanager
    async def serve(app):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            address, port = sock.getsockname()
            server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
            running = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        if running.done():
                            await running
                            raise RuntimeError("The test HTTP server did not start")
                        await asyncio.sleep(0.01)
                yield f"http://{address}:{port}"
            finally:
                server.should_exit = True
                await running

    return serve
