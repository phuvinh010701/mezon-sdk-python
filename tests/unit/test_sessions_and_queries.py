"""
Tests for session renewal, socket queries and errors.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import jwt
import pytest
from aiohttp import web
from websockets.asyncio.server import serve

import mezon.client as client_module
from mezon import (
    Events,
    MezonApi,
    MezonClient,
    MezonError,
    ServerError,
    SocketNotConnectedError,
)
from mezon.managers.session import SessionManager
from mezon.protobuf.api import api_pb2
from mezon.protobuf.rtapi import realtime_pb2
from mezon.session import Session
from mezon.socket.default_socket import Socket


def make_session(lifetime: int) -> Session:
    """Create a session whose token expires after some seconds."""
    token = jwt.encode({"exp": int(time.time()) + lifetime}, "x" * 32)
    return Session.restore(
        {
            "token": token,
            "refresh_token": token,
            "api_url": "https://api.example.com",
            "id_token": "",
            "ws_url": "sock.example.com",
        }
    )


def query_socket(body: bytes) -> Socket:
    """Create a socket which answers every API request with a body."""
    socket = Socket("unused")
    socket._send_with_cid = AsyncMock(return_value={"api_response": True, "body": body})
    return socket


def sent_request(socket: Socket) -> realtime_pb2.ApiRequestEvent:
    """Get the last API request sent over a socket."""
    return socket._send_with_cid.await_args.args[0].api_request_event


class TestSessionRenewal:
    @pytest.mark.asyncio
    async def test_expired_token_is_renewed_once_and_used(self):
        seen: list[str] = []

        async def handler(request: web.Request) -> web.Response:
            seen.append(request.headers["Authorization"])
            return web.Response(body=b"", content_type="application/proto")

        app = web.Application()
        app.router.add_post("/{path:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        client = MezonClient(1, "key")
        api = MezonApi(1, "key", f"http://127.0.0.1:{port}", 2000, rate_limit=10)
        api.token_provider = client._get_valid_token
        old, new = make_session(10), make_session(3600)
        client.session_manager = SessionManager(api, old)

        async def authenticate() -> Session:
            await asyncio.sleep(0.01)
            return new

        client.get_session = AsyncMock(side_effect=authenticate)
        try:
            results = await asyncio.gather(
                api.update_role(old.token, 1, {"title": "a"}),
                api.list_clans_descs(old.token),
            )
        finally:
            await api.close()
            await runner.cleanup()

        assert results[0] is True
        assert seen == [f"Bearer {new.token}"] * 2
        client.get_session.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_valid_token_is_kept(self):
        client = MezonClient(1, "key")
        session = make_session(3600)
        client.session_manager = SessionManager(Mock(), session)
        client.get_session = AsyncMock()

        assert await client._get_valid_token() == session.token
        client.get_session.assert_not_awaited()

    def test_restore_accepts_a_dictionary(self):
        assert make_session(3600).ws_url == "wss://sock.example.com"


class TestQueries:
    @pytest.mark.asyncio
    async def test_emojis_and_stickers_are_filtered_by_clan(self):
        emojis = api_pb2.EmojiListedResponse(
            emoji_list=[
                api_pb2.ClanEmoji(id=1, clan_id=5),
                api_pb2.ClanEmoji(id=2, clan_id=6),
            ]
        )
        socket = query_socket(emojis.SerializeToString())
        result = await socket.list_clan_emoji_by_clan_id(5)
        assert [emoji["id"] for emoji in result["emoji_list"]] == ["1"]
        assert sent_request(socket).api_index == 16

        stickers = api_pb2.StickerListedResponse(
            stickers=[api_pb2.ClanSticker(id=3, clan_id=5)]
        )
        socket = query_socket(stickers.SerializeToString())
        assert len((await socket.list_clan_stickers_by_clan_id(5))["stickers"]) == 1
        assert sent_request(socket).api_index == 25

    @pytest.mark.asyncio
    async def test_channels_and_notification_settings(self):
        channels = api_pb2.ChannelDescList(
            channeldesc=[api_pb2.ChannelDescription(channel_id=8)]
        )
        socket = query_socket(channels.SerializeToString())
        result = await socket.list_channel_by_user_id()
        assert result["channeldesc"][0]["channel_id"] == "8"
        assert sent_request(socket).api_index == 32

        setting = api_pb2.NotificationUserChannel(notification_setting_type=2)
        socket = query_socket(setting.SerializeToString())
        result = await socket.get_notification_channel_setting(8)
        assert result["notification_setting_type"] == 2
        request = sent_request(socket)
        assert request.api_index == 13
        assert api_pb2.NotificationChannel.FromString(request.body).channel_id == 8

        await socket.get_notification_category_setting(9)
        assert sent_request(socket).api_index == 204
        await socket.get_notification_clan_setting(5)
        assert sent_request(socket).api_index == 9

    @pytest.mark.asyncio
    async def test_queries_without_server_support_say_so(self):
        socket = Socket("unused")
        with pytest.raises(NotImplementedError):
            await socket.hashtag_dm_list(["1"], 10)
        with pytest.raises(NotImplementedError):
            await socket.get_notification_react_message(1)

    @pytest.mark.asyncio
    async def test_update_status_sends_status_or_offline(self):
        adapter = SimpleNamespace(is_open=lambda: True, send=AsyncMock())
        socket = Socket("unused", adapter=adapter)

        await socket.update_status("busy")
        await socket.update_status()

        busy, offline = (call.args[0] for call in adapter.send.await_args_list)
        assert busy.status_update.status.value == "busy"
        assert offline.WhichOneof("message") == "status_update"
        assert not offline.status_update.HasField("status")


class TestErrors:
    @pytest.mark.asyncio
    async def test_refused_requests_raise_server_error(self):
        async def refuse(connection) -> None:
            async for data in connection:
                envelope = realtime_pb2.Envelope.FromString(data)
                if envelope.HasField("api_request_event"):
                    code = ((403 << 16) | 0xFF).to_bytes(4, "big")
                    cid = envelope.cid.to_bytes(2, "big")
                    await connection.send(b"\xff" + cid + code + b"Permission denied")
                else:
                    answer = realtime_pb2.Envelope(cid=envelope.cid)
                    answer.error.code = 3
                    answer.error.message = "bad input"
                    await connection.send(answer.SerializeToString())

        async with serve(refuse, "127.0.0.1", 0, subprotocols=["protobuf"]) as server:
            port = server.sockets[0].getsockname()[1]
            socket = Socket(f"127.0.0.1:{port}")
            await socket.connect(SimpleNamespace(token="t"))
            with pytest.raises(ServerError, match="Permission denied") as refused:
                await socket.list_channel_by_user_id()
            with pytest.raises(ServerError, match="bad input") as invalid:
                await socket.join_clan_chat(1)
            await socket.close()

        assert (refused.value.code, invalid.value.code) == (403, 3)

    @pytest.mark.asyncio
    async def test_closed_socket_raises_connection_error(self):
        with pytest.raises(SocketNotConnectedError) as error:
            await Socket("unused").join_clan_chat(1)

        assert isinstance(error.value, MezonError)
        assert isinstance(error.value, ConnectionError)

    @pytest.mark.asyncio
    async def test_agent_sse_without_url_raises(self):
        with pytest.raises(ValueError, match="agent_event_url"):
            await MezonClient(1, "key").connect_ai_agent_sse()


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_handlers_registered_after_disconnect_still_run(self):
        client = MezonClient(1, "key")
        socket = Socket("unused", event_manager=client.event_manager)
        client.socket_manager = SimpleNamespace(get_socket=lambda: socket)
        await client.disconnect()

        received = asyncio.Event()
        client.on(Events.CHANNEL_CREATED, lambda _: received.set())
        await socket.event_manager.emit(Events.CHANNEL_CREATED, Mock())

        assert received.is_set()

    @pytest.mark.asyncio
    async def test_disconnect_stops_a_running_reconnection(self, monkeypatch):
        monkeypatch.setattr(client_module, "STABLE_CONNECTION_S", 0)
        client = MezonClient(1, "key")
        client._enable_auto_reconnect = True
        client.get_session = AsyncMock(side_effect=asyncio.Event().wait)
        client.socket_manager = SimpleNamespace(get_socket=lambda: Socket("unused"))

        reconnecting = asyncio.create_task(client._reconnect())
        await asyncio.sleep(0)
        async with asyncio.timeout(1):
            await client.disconnect()

        assert reconnecting.cancelled()
        assert client._reconnect_task is None
