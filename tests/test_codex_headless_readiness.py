"""The detached input proof is bound to the exact launch and socket peer."""

import asyncio
import hashlib
import json
import os
import uuid

import pytest

from ai_cli import codex_headless_readiness, codex_session


@pytest.mark.skipif(os.name != "posix", reason="Unix socket and process credentials required")
def test_listener_reports_empty_only_for_confirmed_launch(tmp_path, monkeypatch):
    async def exercise():
        record = tmp_path / "slot.codex.json"
        launch_value = "example"
        thread = str(uuid.uuid4())
        slot = {
            "slot": "example",
            "in_flight": {"token": launch_value, "writer": {"pid": os.getpid()}},
            "phase": "confirmed",
            "thread_id": thread,
        }
        monkeypatch.setenv(codex_session.SLOT_RECORD_ENV, str(record))
        monkeypatch.setenv(codex_session.LAUNCH_TOKEN_ENV, launch_value)
        monkeypatch.setenv("TMUX_PANE", "%12")
        monkeypatch.setattr(codex_session, "_read", lambda _path: slot)
        empty = [True]
        listener = await codex_headless_readiness.start(lambda: thread, lambda: empty[0])
        assert listener is not None
        metadata = json.loads(listener.record.read_bytes())
        assert metadata["slot_launch"] == hashlib.sha256(launch_value.encode()).hexdigest()
        assert await codex_headless_readiness.start(lambda: thread, lambda: True) is None
        assert json.loads(listener.record.read_bytes()) == metadata

        async def query(nonce):
            reader, writer = await asyncio.open_unix_connection(metadata["path"])
            writer.write(json.dumps({"nonce": nonce}).encode() + b"\n")
            await writer.drain()
            answer = await reader.readline()
            writer.close()
            await writer.wait_closed()
            return json.loads(answer) if answer else None

        try:
            nonce = str(uuid.uuid4())
            result = await query(nonce)
            assert result["nonce"] == nonce
            assert result["thread"] == thread
            assert result["pid"] == os.getpid()
            assert result["pane"] == "%12"
            assert result["empty"] is True
            empty[0] = False
            assert (await query(str(uuid.uuid4())))["empty"] is False
            slot["phase"] = "starting"
            assert await query(str(uuid.uuid4())) is None
        finally:
            await listener.close()
        assert not listener.record.exists()

    asyncio.run(exercise())
