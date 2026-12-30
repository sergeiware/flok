"""Transport protocol contract for multiplexing the private app-server stream.

Out-of-order replies and server requests cannot cheaply be forced through a real
model session, so these tests drive a socket-level engine simulator.
"""

import asyncio
import json

import pytest

from ai_cli.codex_engine_rpc import EngineRpc, EngineRpcError


def test_given_interleaved_engine_messages_when_replies_arrive_then_each_request_gets_its_own_result():
    async def exercise():
        received = []

        async def engine(reader, writer):
            first = json.loads(await reader.readline())
            second = json.loads(await reader.readline())
            messages = [
                {"method": "thread/settings/updated", "params": {"threadId": "t"}},
                {"id": first["id"], "method": "item/commandExecution/requestApproval", "params": {}},
                {"id": second["id"], "result": {"for": second["method"]}},
                {"id": first["id"], "result": {"for": first["method"]}},
            ]
            for message in messages:
                writer.write(json.dumps(message).encode() + b"\n")
            await writer.drain()
            await reader.read()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(engine, "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            rpc = EngineRpc(reader, writer, received.append)
            try:
                first, second = await asyncio.gather(rpc.request("first", {}), rpc.request("second", {}))
                assert first["result"] == {"for": "first"}
                assert second["result"] == {"for": "second"}
                assert [message["method"] for message in received] == [
                    "thread/settings/updated",
                    "item/commandExecution/requestApproval",
                ]
            finally:
                await rpc.close()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(exercise())


def test_given_engine_disconnects_before_reply_when_request_waits_then_it_fails():
    async def exercise():
        async def engine(reader, writer):
            await reader.readline()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(engine, "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
            rpc = EngineRpc(reader, writer, lambda _: None)
            try:
                with pytest.raises(EngineRpcError, match="closed"):
                    await rpc.request("thread/resume", {})
                with pytest.raises(EngineRpcError, match="closed"):
                    await rpc.request("turn/start", {})
            finally:
                await rpc.close()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(exercise())


def test_given_request_waits_when_transport_is_closed_then_the_request_fails():
    async def exercise():
        got_request = asyncio.Event()

        async def engine(reader, writer):
            await reader.readline()
            got_request.set()
            await reader.read()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(engine, "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
            rpc = EngineRpc(reader, writer, lambda _: None)
            pending = asyncio.create_task(rpc.request("thread/resume", {}))
            await got_request.wait()
            await rpc.close()
            with pytest.raises(EngineRpcError, match="closed"):
                await pending
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(exercise())
