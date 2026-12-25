"""
Regression tests for connection handling, run against local servers where possible.
"""

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from websockets.asyncio.server import serve

import mezon.client as client_module
from mezon import MezonClient
from mezon.api.mezon_api import MezonApi
from mezon.constants import Events
from mezon.exceptions import ServerError
from mezon.managers.cache import CacheManager
from mezon.managers.event import EventManager
from mezon.models import ApiClanDesc
from mezon.protobuf.rtapi import realtime_pb2
from mezon.socket.default_socket import MAX_CID, Socket

API_OK = (0xFF).to_bytes(4, "big")


def raw_response(cid: int, body: bytes = b"ok") -> bytes:
    """Build a complete raw API response frame."""
    return b"\xff" + cid.to_bytes(2, "big") + API_OK + body


async def start_server(handler):
    """Start a local WebSocket server and return it with its host:port."""
    server = await serve(handler, "127.0.0.1", 0, subprotocols=["protobuf"])
    return server, f"127.0.0.1:{server.sockets[0].getsockname()[1]}"


async def echo(connection) -> None:
    """Acknowledge every envelope, with a raw frame for API requests."""
    async for data in connection:
        envelope = realtime_pb2.Envelope.FromString(data)
        if envelope.HasField("api_request_event"):
            await connection.send(raw_response(envelope.cid))
        else:
            await connection.send(data)


def make_client(**kwargs) -> MezonClient:
    """Create a client without token transfer support."""
    return MezonClient(1, "key", mmn_api_url="", zk_api_url="", **kwargs)


async def wait_until(condition, timeout: float = 3) -> None:
    """Wait until a condition holds."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


class TestCommandIds:
    def test_cid_wraps_and_skips_pending(self):
        socket = Socket("unused")
        socket.next_cid = MAX_CID
        socket.cids[1] = Mock()

        assert [socket.generate_cid() for _ in range(3)] == [MAX_CID, 2, 3]

    @pytest.mark.asyncio
    async def test_api_requests_work_past_the_16_bit_limit(self):
        server, address = await start_server(echo)
        async with server:
            socket = Socket(address)
            await socket.connect(SimpleNamespace(token="t"))
            socket.next_cid = MAX_CID
            results = [
                await socket._send_api_request("DeleteChannelMessage", b"", 1000)
                for _ in range(3)
            ]
            await socket.close()

        assert results == [b"ok"] * 3


class TestPendingRequests:
    @pytest.mark.asyncio
    async def test_connection_loss_fails_pending_requests_at_once(self):
        async def drop(connection) -> None:
            await connection.recv()

        server, address = await start_server(drop)
        async with server:
            socket = Socket(address)
            await socket.connect(SimpleNamespace(token="t"))
            started = time.monotonic()
            with pytest.raises(ConnectionError):
                await socket.join_clan_chat(1)

        assert time.monotonic() - started < 2
        assert not socket.cids

    @pytest.mark.asyncio
    async def test_timeout_and_cancellation_are_distinct(self):
        socket = Socket(
            "unused", adapter=SimpleNamespace(is_open=lambda: True, send=AsyncMock())
        )
        with pytest.raises(TimeoutError, match="timed out"):
            await socket._send_with_cid(realtime_pb2.Envelope(), timeout_ms=10)

        task = asyncio.create_task(socket._send_with_cid(realtime_pb2.Envelope()))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not socket.cids

    @pytest.mark.asyncio
    async def test_undecodable_message_does_not_end_the_connection(self):
        async def garbage_then_echo(connection) -> None:
            await connection.send(b"\x0a\xff")
            await echo(connection)

        server, address = await start_server(garbage_then_echo)
        async with server:
            socket = Socket(address)
            await socket.connect(SimpleNamespace(token="t"))
            await socket.join_clan_chat(1)
            assert socket.is_open()
            await socket.close()


class TestChannelsAndEphemeral:
    @pytest.mark.asyncio
    async def test_rejoin_replays_joins_and_forgets_refused_channels(self):
        socket = Socket("unused")
        socket._send_with_cid = AsyncMock()
        for channel_id in (1, 2, 3):
            await socket.join_chat(9, channel_id, 1)
        await socket.leave_chat(9, 3, 1, True)

        async def refuse_second(envelope):
            if envelope.channel_join.channel_id == 2:
                raise ServerError(3, "refused")

        socket._send_with_cid = AsyncMock(side_effect=refuse_second)
        await socket.rejoin_channels()

        assert socket._send_with_cid.await_count == 2
        assert set(socket._joined_channels) == {1}

    @pytest.mark.asyncio
    async def test_ephemeral_message_gets_an_id_which_is_returned(self):
        socket = Socket("unused")
        response = realtime_pb2.Envelope()
        response.channel_message.channel_id = 3
        socket._send_with_cid = AsyncMock(return_value=response)

        ack = await socket.write_ephemeral_message([1], 2, 3, 2, True, {"t": "x"})
        sent = socket._send_with_cid.await_args.args[0].ephemeral_message_send

        assert sent.message.id > 0
        assert ack.message_id == sent.message.id

        await socket.write_ephemeral_message(
            [1], 2, 3, 2, True, {"t": "y"}, message_id=77
        )
        sent = socket._send_with_cid.await_args.args[0].ephemeral_message_send
        assert sent.message.id == 77


class TestReconnect:
    @pytest.fixture(autouse=True)
    def fast_backoff(self, monkeypatch):
        monkeypatch.setattr(client_module, "RECONNECT_INITIAL_DELAY_S", 0.01)
        monkeypatch.setattr(client_module, "STABLE_CONNECTION_S", 0)

    def prepare(self, client: MezonClient, monkeypatch, addresses: list[str]) -> None:
        """Make each authentication return the next address, without HTTP."""
        sessions = [
            SimpleNamespace(
                api_url="http://127.0.0.1:1",
                ws_url=f"ws://{address}",
                token=f"token-{index}",
                id_token="",
            )
            for index, address in enumerate(addresses)
        ]
        client.get_session = AsyncMock(side_effect=sessions)
        monkeypatch.setattr(
            MezonApi,
            "list_clans_descs",
            AsyncMock(
                side_effect=lambda token: SimpleNamespace(
                    clandesc=[ApiClanDesc(clan_id=5, clan_name="Five")]
                )
            ),
        )
        monkeypatch.setattr(
            MezonApi, "list_channel_descs", AsyncMock(return_value=None)
        )

    @pytest.mark.asyncio
    async def test_reconnect_uses_new_endpoint_and_session(self, monkeypatch):
        first, first_address = await start_server(echo)
        joined: list[int] = []

        async def second_handler(connection) -> None:
            async for data in connection:
                envelope = realtime_pb2.Envelope.FromString(data)
                if envelope.HasField("channel_join"):
                    joined.append(envelope.channel_join.channel_id)
                await connection.send(data)

        second, second_address = await start_server(second_handler)
        client = make_client(use_ssl=False)
        self.prepare(client, monkeypatch, [first_address, second_address])

        async with second:
            await client.login()
            clan, channel_manager = client.clans.get(5), client.channel_manager
            socket = client.socket_manager.get_socket()
            await socket.join_chat(5, 50, 1)

            first.close()
            await wait_until(lambda: client.get_session.await_count == 2)
            await wait_until(lambda: client._reconnect_task is None)

            assert socket.is_open()
            assert socket.ws_url == second_address
            assert joined == [50]
            assert client.clans.get(5) is clan
            assert clan.session_token == "token-1"
            assert client.channel_manager is channel_manager
            assert channel_manager.session_manager.get_session().token == "token-1"
            await client.disconnect()

    @pytest.mark.asyncio
    async def test_only_one_reconnection_runs(self):
        client = make_client()
        client._enable_auto_reconnect = True
        client._connected_at = time.monotonic()
        release = asyncio.Event()
        client._retry_connection = AsyncMock(side_effect=release.wait)

        first = asyncio.create_task(client._reconnect())
        await asyncio.sleep(0)
        await client._reconnect()
        release.set()
        await first

        client._retry_connection.assert_awaited_once()
        assert client._reconnect_task is None

    @pytest.mark.asyncio
    async def test_short_lived_connections_back_off(self, monkeypatch):
        monkeypatch.setattr(client_module, "STABLE_CONNECTION_S", 60)
        client = make_client()
        client._enable_auto_reconnect = True
        client._retry_connection = AsyncMock()
        client._unstable_delay = 0.01
        client._connected_at = time.monotonic()

        await client._reconnect()
        await client._reconnect()

        assert client._unstable_delay == pytest.approx(0.04)

    @pytest.mark.asyncio
    async def test_retry_goes_on_past_ten_failures(self):
        client = make_client()
        client.initialize_managers = AsyncMock()
        client.get_session = AsyncMock(side_effect=[OSError()] * 15 + ["session"])

        await client._retry_connection(initial_delay=0, max_delay=0)

        assert client.get_session.await_count == 16

    @pytest.mark.asyncio
    async def test_socket_lost_during_initialization_is_retried(self):
        client = make_client()
        client.get_session = AsyncMock()
        client.initialize_managers = AsyncMock()
        is_open = Mock(side_effect=[False, True])
        client.socket_manager = SimpleNamespace(
            get_socket=lambda: SimpleNamespace(is_open=is_open)
        )

        await client._retry_connection(initial_delay=0, max_delay=0)

        assert client.initialize_managers.await_count == 2


class TestTokenTransferSetup:
    @pytest.mark.asyncio
    async def test_login_survives_zk_failure_and_send_token_retries(self, caplog):
        client = MezonClient(1, "key")
        client.get_session = AsyncMock()
        client.initialize_managers = AsyncMock()
        client._setup_reconnect_handlers = Mock()
        client.mmn_client = Mock(
            generate_ephemeral_key_pair=Mock(
                return_value=SimpleNamespace(public_key="pub", private_key="s3cret")
            ),
            get_address_from_user_id=Mock(return_value="address"),
            get_current_nonce=AsyncMock(return_value=SimpleNamespace(nonce=1)),
            scale_amount_to_decimals=Mock(return_value="100"),
            send_transaction=AsyncMock(return_value="sent"),
        )
        proof = SimpleNamespace(proof="proof", public_input="input")
        client.get_zk_proof = AsyncMock(side_effect=[OSError("down"), proof])

        await client.login()
        assert client.zk_proof is None

        with caplog.at_level(logging.DEBUG):
            logging.getLogger("mezon").propagate = True
            result = await client.send_token(
                SimpleNamespace(receiver_id=2, amount=1, note="n")
            )

        assert result == "sent"
        assert client.mmn_client.send_transaction.await_args.args[0].nonce == 2
        assert "s3cret" not in caplog.text


class TestAgentSse:
    @pytest.mark.asyncio
    async def test_stream_outlives_request_timeout_and_reconnects(self, monkeypatch):
        monkeypatch.setattr(client_module, "AGENT_SSE_RECONNECT_DELAY_S", 0)
        monkeypatch.setattr(client_module.random, "uniform", lambda a, b: 0)
        connections = 0
        room = json.dumps(
            {
                "event_type": "room_started",
                "event_id": "1",
                "timestamp": "0",
                "room": {"room_id": "1", "room_name": "room"},
            }
        )

        async def stream(request: web.Request) -> web.StreamResponse:
            nonlocal connections
            connections += 1
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(b"data: not json\n\n")
            await asyncio.sleep(0.3)
            await response.write(f"data: {room}\n\n".encode())
            return response

        app = web.Application()
        app.router.add_get("/sse", stream)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        client = make_client(timeout=100, agent_event_url=f"http://127.0.0.1:{port}")
        received: list[str] = []
        client.on(Events.AI_AGENT_SESSION_STARTED, lambda e: received.append(e))
        try:
            await client.connect_ai_agent_sse("sse")
            await wait_until(lambda: len(received) >= 2)
        finally:
            await client.disconnect_ai_agent_sse()
            await runner.cleanup()

        assert connections >= 2


class TestCredentialsAndUrls:
    @pytest.mark.asyncio
    async def test_token_is_not_logged_on_connect(self, caplog):
        server, address = await start_server(echo)
        logger = logging.getLogger("mezon.socket.websocket_adapter")
        async with server:
            socket = Socket(address)
            with caplog.at_level(logging.DEBUG, logger=logger.name):
                await socket.connect(SimpleNamespace(token="s3cret"))
            await socket.close()

        messages = [r.getMessage() for r in caplog.records if r.name == logger.name]
        assert not any("s3cret" in message for message in messages)

    @pytest.mark.asyncio
    async def test_absolute_url_is_not_joined_to_base_url(self):
        async def play(request: web.Request) -> web.Response:
            return web.json_response({"path": request.path})

        app = web.Application()
        app.router.add_post("/play", play)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        api = MezonApi(1, "key", "http://127.0.0.1:1", 2000)
        try:
            result = await api.call_api("POST", f"http://127.0.0.1:{port}/play")
        finally:
            await api.close()
            await runner.cleanup()

        assert result == {"path": "/play"}


class TestTasks:
    @pytest.mark.asyncio
    async def test_cancelled_fetch_does_not_fail_other_callers(self):
        release = asyncio.Event()

        async def fetcher(key: int) -> int:
            await release.wait()
            return key * 2

        cache = CacheManager(fetcher)
        first = asyncio.create_task(cache.fetch(1))
        await asyncio.sleep(0)
        second = asyncio.create_task(cache.fetch(1))
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        release.set()

        assert await second == 2
        assert first.cancelled()

    @pytest.mark.asyncio
    async def test_running_handlers_are_strongly_referenced(self):
        manager = EventManager()
        release = asyncio.Event()

        async def handler() -> None:
            await release.wait()

        manager.on(Events.CHANNEL_MESSAGE, handler)
        await manager.emit(Events.CHANNEL_MESSAGE)
        assert len(manager._handler_tasks) == 1

        release.set()
        await wait_until(lambda: not manager._handler_tasks)
