"""Private, process-bound read-only view of a detached driver's input buffer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import psutil

from . import codex_control, codex_session


@dataclass
class Listener:
    server: asyncio.AbstractServer
    directory: tempfile.TemporaryDirectory
    record: Path
    contents: bytes

    async def close(self) -> None:
        self.server.close()
        await self.server.wait_closed()
        try:
            if self.record.read_bytes() == self.contents:
                self.record.unlink()
        except OSError:
            pass
        finally:
            self.directory.cleanup()


async def start(thread: Callable[[], str | None], empty: Callable[[], bool]) -> Listener | None:
    """Publish a complete record without replacing a live launch; unavailable proof stays unavailable."""
    server = None
    directory = None
    try:
        record = Path(os.environ[codex_session.SLOT_RECORD_ENV])
        token = os.environ[codex_session.LAUNCH_TOKEN_ENV]
        pane = os.environ["TMUX_PANE"]
        slot = codex_session._read(record)
        pid = os.getpid()
        birth = psutil.Process(pid).create_time()
        if slot["in_flight"]["token"] != token or slot["in_flight"]["writer"]["pid"] != pid or not pane.startswith("%"):
            return None
        generation = hashlib.sha256(token.encode()).hexdigest()
        directory = tempfile.TemporaryDirectory(prefix="ai-cx-input-", dir="/tmp")
        path = str(Path(directory.name) / "s")
        metadata = {
            "schema_version": 1,
            "slot_launch": generation,
            "slot": slot["slot"],
            "pid": pid,
            "started_at": birth,
            "pane": pane,
            "path": path,
        }

        async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                _pid, uid = codex_control._peer(writer.get_extra_info("socket"))
                raw = await asyncio.wait_for(reader.readline(), timeout=1)
                query = json.loads(raw)
                nonce = query.get("nonce") if isinstance(query, dict) else None
                current = codex_session._read(record)
                if (
                    uid != os.geteuid()
                    or not isinstance(nonce, str)
                    or str(uuid.UUID(nonce)) != nonce
                    or current["in_flight"]["token"] != token
                    or current["in_flight"]["writer"]["pid"] != pid
                    or current["phase"] != "confirmed"
                    or current["thread_id"] != thread()
                    or psutil.Process(pid).create_time() != birth
                ):
                    return
                reply = {**metadata, "thread": thread(), "nonce": nonce, "empty": empty()}
                writer.write(json.dumps(reply).encode() + b"\n")
                await writer.drain()
            except (OSError, ValueError, TypeError, KeyError, psutil.Error, TimeoutError):
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_unix_server(answer, path)
        publication = record.with_name(f"{record.stem}.{generation}.headless-v1.json")
        contents = (json.dumps(metadata) + "\n").encode()
        fd, temporary = tempfile.mkstemp(prefix=".headless-input-", dir=record.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(contents)
            os.link(temporary, publication, follow_symlinks=False)
        finally:
            Path(temporary).unlink()
        return Listener(server, directory, publication, contents)
    except (OSError, ValueError, TypeError, KeyError, psutil.Error):
        if server is not None:
            server.close()
            await server.wait_closed()
        if directory is not None:
            directory.cleanup()
        return None
