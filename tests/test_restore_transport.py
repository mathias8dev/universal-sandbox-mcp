"""Interrupt the HTTP exchange at each phase of a restore and reopen the queue."""

import asyncio
import json
from contextlib import closing

import httpx
import pytest
from mcp_storage import S3, Storage

from gateway.cloud_copy import RunnerFiles
from runner import app as bridge


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["resume", "append", "prepare", "commit"])
@pytest.mark.parametrize("sent", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("next_action", ["retry", "cancel", "competing-write"])
async def test_restore_with_lost_runner_response(
    tmp_path, local_s3, serve_app, monkeypatch, phase, sent, next_action
):
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "movie"
    original = b"abcdef" * 10000
    monkeypatch.setattr(bridge.core, "ROOT", root)
    monkeypatch.setattr(bridge, "RUNNER_TOKEN", "test-only")
    monkeypatch.setattr(bridge, "_prepared_restores", {})
    provider = S3("archive", "us-east-1", "https://s3.example.test", "test", "test")
    interrupted = False

    class InterruptedClient(httpx.Client):
        def send(self, request, **kwargs):
            nonlocal interrupted
            if request.url.path == "/restore":
                current = "append"
            else:
                message = json.loads(request.content)
                if message["operation"] == "prepare_restore":
                    current = "prepare"
                elif message["operation"] == "restore_file":
                    current = (
                        "commit" if message["arguments"].get("commit") else "resume"
                    )
                else:
                    current = None
            if interrupted or current != phase:
                return super().send(request, **kwargs)
            interrupted = True
            if sent:
                response = super().send(request, **kwargs)
                response.raise_for_status()
                response.close()
            raise httpx.ReadError("interrupted fixture", request=request)

    def store(name="host"):
        return closing(
            Storage(tmp_path / name, namespace="test", s3=provider, cloud_recovery=True)
        )

    def exercise(address):
        headers = {"Authorization": "Bearer test-only"}
        runner = RunnerFiles(address, headers, httpx.Timeout(10))
        with store() as first:
            first.jobs.enable_history("workspace")
            first.jobs.register_sink("workspace", runner.sink)
            first.save("video", original)
            job = first.jobs.restore("video", "movie", provider="workspace")
            with monkeypatch.context() as change:
                change.setattr(
                    runner,
                    "_client",
                    lambda: InterruptedClient(headers=headers, trust_env=False),
                )
                (waiting,) = first.jobs.run_pending()
            assert interrupted, f"The runner did not receive the {phase} request"
            assert waiting.state == "waiting" and not waiting.failures, waiting
        published = sent and phase == "commit"
        assert target.exists() == published
        if published:
            assert target.read_bytes() == original
        if next_action == "competing-write":
            target.write_bytes(b"independent")
        with store() as restart:
            restart.jobs.enable_history("workspace")
            restart.jobs.register_sink("workspace", runner.sink)
            if next_action == "cancel":
                restart.jobs.cancel(job.id)
            else:
                restart.jobs.retry(job.id)
            restart.jobs.run_pending()
            result = restart.jobs.status(job.id)
            if next_action == "competing-write":
                assert target.read_bytes() == b"independent"
                assert result.state == "failed"
                restart.jobs.discard_work(job.id)
            elif next_action == "cancel" and not published:
                assert result.state == "cancelled" and not target.exists()
            else:
                assert target.read_bytes() == original
                assert result.state == "done"
            assert not list(root.glob(".mcs-restore-*"))
        with store("cold") as cold:
            cold.jobs.enable_history("workspace")
            receipts = {j.id for j in cold.jobs.list_jobs() if j.state == "done"}
            assert (job.id in receipts) == (result.state == "done")
            assert cold.read("video") == original

    async with serve_app(bridge.app) as address:
        await asyncio.to_thread(exercise, address)
