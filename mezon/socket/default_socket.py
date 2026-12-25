"""
Copyright 2020 The Mezon Authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

import asyncio
import time
from typing import Any, TypeVar

import google.protobuf.message
from google.protobuf import json_format
from pydantic import BaseModel

from mezon.exceptions import (
    ServerError,
    SocketNotConnectedError,
    UnexpectedResponseError,
)
from mezon.managers.event import EventManager
from mezon.models import convert_envelope_to_pydantic
from mezon.protobuf.api import api_pb2
from mezon.protobuf.rtapi import realtime_pb2
from mezon.protobuf.utils import parse_protobuf
from mezon.utils.helper import generate_snowflake_id
from mezon.utils.logger import get_logger

from ..models import (
    ApiMessageAttachment,
    ApiMessageMention,
    ApiMessageReaction,
    ApiMessageRef,
    ChannelMessageAck,
    ChannelMessageContent,
)
from ..session import Session
from .message_builder import (
    ChannelMessageBuilder,
    ChannelMessageUpdateBuilder,
    EphemeralMessageBuilder,
    MessageReactionBuilder,
)
from .promise_executor import PromiseExecutor
from .websocket_adapter import WebSocketAdapterPb

logger = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)

PREFIX_RAW = 0xFF
RAW_HEADER_LENGTH = 7
CODE_FIN = 0xFF

# Raw API responses carry the cid in 16 bits, so a larger cid can never be matched.
MAX_CID = 0xFFFF

API_NAME_INDEX = {
    "GetNotificationClan": 9,
    "GetNotificationChannel": 13,
    "GetListEmojisByUserId": 16,
    "GetListStickersByUserId": 25,
    "ListChannelByUserId": 32,
    "UpdateChannelMessage": 181,
    "DeleteChannelMessage": 182,
    "GetNotificationCategory": 204,
}


def _to_dict(message: google.protobuf.message.Message) -> dict[str, Any]:
    """
    Convert a protobuf message to a dict with the original field names.

    Args:
        message: The protobuf message

    Returns:
        The message fields; 64-bit integers are strings
    """
    return json_format.MessageToDict(message, preserving_proto_field_name=True)


class Socket:
    """
    A socket connection to Mezon server
    """

    DEFAULT_HEARTBEAT_TIMEOUT_MS = 10000
    DEFAULT_SEND_TIMEOUT_MS = 10000
    DEFAULT_CONNECT_TIMEOUT_MS = 30000
    RAW_STREAM_TIMEOUT_S = 30.0

    def __init__(
        self,
        ws_url: str,
        use_ssl: bool = False,
        adapter: WebSocketAdapterPb | None = None,
        send_timeout_ms: int = DEFAULT_SEND_TIMEOUT_MS,
        event_manager: EventManager | None = None,
    ):
        """
        Initialize Socket.

        Args:
            ws_url: WebSocket host/path returned by authenticate
            use_ssl: Whether to use SSL (wss://)
            adapter: WebSocket adapter instance
            send_timeout_ms: Timeout for send operations
            event_manager: EventManager instance for handling events
        """
        self.ws_url = ws_url
        self.use_ssl = use_ssl
        self.websocket_scheme = use_ssl and "wss" or "ws"
        self.send_timeout_ms = send_timeout_ms
        self.event_manager = event_manager or EventManager()

        self.cids: dict[int, PromiseExecutor] = {}
        self.next_cid = 1
        self._raw_streams: dict[int, list[bytes]] = {}
        self._raw_stream_started_at: dict[int, float] = {}
        self._event_tasks: set[asyncio.Task] = set()
        self._joined_channels: dict[int, dict[str, Any]] = {}

        self.adapter = adapter or WebSocketAdapterPb()

        self.session: Session | None = None

        self._heartbeat_timeout_ms = self.DEFAULT_HEARTBEAT_TIMEOUT_MS
        self._heartbeat_task: asyncio.Task | None = None
        self._listen_task: asyncio.Task | None = None

        self.ondisconnect: callable | None = None
        self.onerror: callable | None = None
        self.onheartbeattimeout: callable | None = None
        self.onconnect: callable | None = None

        self._intentional_close = False

    def generate_cid(self) -> int:
        """
        Generate a command ID for RPC calls.

        IDs cycle through 1..65535, skipping those still awaiting a response.

        Returns:
            Command ID as integer

        Raises:
            RuntimeError: If every command ID is awaiting a response
        """
        for _ in range(MAX_CID):
            cid = self.next_cid
            self.next_cid = 1 if cid >= MAX_CID else cid + 1
            if cid not in self.cids:
                return cid
        raise RuntimeError(f"Too many requests in flight ({MAX_CID})")

    def update_endpoint(self, ws_url: str, use_ssl: bool) -> None:
        """
        Set the endpoint used by the next connection.

        Args:
            ws_url: WebSocket host/path returned by authenticate
            use_ssl: Whether to use SSL (wss://)
        """
        self.ws_url = ws_url
        self.use_ssl = use_ssl
        self.websocket_scheme = "wss" if use_ssl else "ws"

    def is_open(self) -> bool:
        """
        Check if socket is open.

        Returns:
            True if open, False otherwise
        """
        return self.adapter.is_open()

    async def close(self) -> None:
        """Close the socket connection and wait for background tasks to finish."""
        self._intentional_close = True

        tasks_to_cancel = []
        if self._heartbeat_task and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            tasks_to_cancel.append(self._heartbeat_task)

        if self._listen_task and not self._listen_task.done():
            self._listen_task.cancel()
            tasks_to_cancel.append(self._listen_task)

        await self.adapter.close()

        if tasks_to_cancel:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks_to_cancel, return_exceptions=True),
                    timeout=5.0,
                )
            except TimeoutError:
                logger.warning("Timed out waiting for background tasks to cancel")

        self._fail_pending_requests()
        self._heartbeat_task = None
        self._listen_task = None

    async def connect(
        self,
        session: Session,
        create_status: bool = False,
        connect_timeout_ms: int = DEFAULT_CONNECT_TIMEOUT_MS,
    ) -> Session:
        """
        Connect to the WebSocket server.

        Args:
            session: User session with token
            create_status: Whether to create status
            connect_timeout_ms: Connection timeout in milliseconds

        Returns:
            The session object

        Raises:
            TimeoutError: If connection times out
            Exception: If connection fails
        """
        if self.adapter.is_open():
            return self.session

        self._intentional_close = False
        self.session = session

        try:
            await asyncio.wait_for(
                self.adapter.connect(
                    self.websocket_scheme,
                    self.ws_url,
                    create_status,
                    session.token,
                ),
                timeout=connect_timeout_ms / 1000,
            )
            await self._start_listen()

            if self.onconnect:
                if asyncio.iscoroutinefunction(self.onconnect):
                    asyncio.create_task(self.onconnect())
                else:
                    asyncio.create_task(asyncio.to_thread(self.onconnect))

            return session
        except TimeoutError:
            raise TimeoutError("The socket timed out when trying to connect.")

    async def _listen(self) -> None:
        """Listen for incoming protobuf messages."""
        try:
            async for message in self.adapter._socket:
                if isinstance(message, bytes):
                    try:
                        self._handle_message(message)
                    except google.protobuf.message.DecodeError as e:
                        logger.warning(f"Skipping undecodable socket message: {e}")
        except Exception as e:  # noqa: BLE001 - any failure ends the connection
            logger.warning(f"WebSocket connection lost: {e}")
        finally:
            self._fail_pending_requests()
            if self.ondisconnect and not self._intentional_close:
                try:
                    if asyncio.iscoroutinefunction(self.ondisconnect):
                        asyncio.create_task(self.ondisconnect(None))
                    else:
                        asyncio.create_task(asyncio.to_thread(self.ondisconnect, None))
                except Exception:
                    logger.exception("Error in disconnect callback")

    def _handle_message(self, message: bytes) -> None:
        """
        Route one incoming binary message to its waiting request or to the events.

        Args:
            message: Raw binary message received from the server
        """
        if message[:1] == bytes([PREFIX_RAW]):
            api_response = self._parse_api_response(message)
            if api_response is None:
                return
            executor = self.cids.get(api_response["cid"])
            if not executor:
                logger.debug(
                    f"No executor found for api response cid: {api_response['cid']}"
                )
            elif api_response["code"] != 0:
                executor.reject(
                    ServerError(
                        api_response["code"],
                        api_response["body"].decode("utf-8", errors="replace"),
                    )
                )
            else:
                executor.resolve(api_response)
            return

        envelope = parse_protobuf(message)
        if envelope.cid:
            executor = self.cids.get(envelope.cid)
            if not executor:
                logger.debug(f"No executor found for cid: {envelope.cid}")
            elif envelope.HasField("error"):
                executor.reject(
                    ServerError(envelope.error.code, envelope.error.message)
                )
            else:
                executor.resolve(envelope)
        elif self.event_manager:
            task = asyncio.create_task(self._emit_event_from_envelope(envelope))
            self._event_tasks.add(task)
            task.add_done_callback(self._event_tasks.discard)

    def _fail_pending_requests(self) -> None:
        """Fail every request still waiting for a response from a lost connection."""
        for executor in list(self.cids.values()):
            executor.reject(
                SocketNotConnectedError(
                    "Socket disconnected before receiving a response."
                )
            )
        self._raw_streams.clear()
        self._raw_stream_started_at.clear()

    def _parse_api_response(self, message: bytes) -> dict[str, Any] | None:
        """Parse raw chunked API responses returned for api_request_event."""
        if not message or message[0] != PREFIX_RAW:
            return None

        if len(message) < RAW_HEADER_LENGTH:
            logger.error("Raw API response packet too small to contain headers")
            return None

        cid = int.from_bytes(message[1:3], "big")
        code = int.from_bytes(message[3:7], "big")
        payload = message[RAW_HEADER_LENGTH:]

        response_code = (code >> 16) & 0xFFFF
        fin_flag = code & 0xFFFF

        self._evict_stale_raw_streams()

        if cid not in self._raw_streams:
            self._raw_stream_started_at[cid] = time.monotonic()
        chunks = self._raw_streams.setdefault(cid, [])
        if fin_flag == CODE_FIN:
            if payload:
                chunks.append(payload)
            body = b"".join(chunks)
            self._raw_streams.pop(cid, None)
            self._raw_stream_started_at.pop(cid, None)
            return {
                "cid": cid,
                "api_response": True,
                "code": response_code,
                "body": body,
            }

        chunks.append(payload)
        return None

    def _evict_stale_raw_streams(self) -> None:
        """Drop raw response streams that never received a FIN chunk."""
        if not self._raw_stream_started_at:
            return

        now = time.monotonic()
        stale_cids = [
            cid
            for cid, started_at in self._raw_stream_started_at.items()
            if now - started_at > self.RAW_STREAM_TIMEOUT_S
        ]
        for cid in stale_cids:
            logger.warning(f"Dropping incomplete raw response stream for cid: {cid}")
            self._raw_streams.pop(cid, None)
            self._raw_stream_started_at.pop(cid, None)

    async def _start_listen(self) -> None:
        """Start the heartbeat ping-pong and listen tasks."""
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._ping_pong())
        if self._listen_task is None or self._listen_task.done():
            self._listen_task = asyncio.create_task(self._listen())

    def _cleanup_cid(self, cid: int, executor: PromiseExecutor) -> None:
        """
        Cleanup executor and remove from tracking dict.

        Args:
            cid: Command ID to cleanup
            executor: The executor to cleanup
        """
        if cid in self.cids:
            del self.cids[cid]
        self._raw_streams.pop(cid, None)
        self._raw_stream_started_at.pop(cid, None)
        executor.cancel()

    async def _ping_pong(self) -> None:
        """
        Heartbeat ping-pong implementation.
        Sends periodic ping messages to keep connection alive and detect timeouts.
        """
        while True:
            await asyncio.sleep(self._heartbeat_timeout_ms / 1000)

            if not self.adapter.is_open():
                logger.debug("Adapter closed, stopping heartbeat")
                return

            try:
                envelope = realtime_pb2.Envelope()
                envelope.ping.CopyFrom(realtime_pb2.Ping())
                await self._send_with_cid(envelope, self._heartbeat_timeout_ms)

            except Exception:  # noqa: BLE001 - any failure means a dead connection
                if self.adapter.is_open():
                    logger.error("Server unreachable from heartbeat")

                    if self.onheartbeattimeout:
                        try:
                            if asyncio.iscoroutinefunction(self.onheartbeattimeout):
                                asyncio.create_task(self.onheartbeattimeout())
                            else:
                                asyncio.create_task(
                                    asyncio.to_thread(self.onheartbeattimeout)
                                )
                        except Exception:
                            logger.exception("Error in heartbeat timeout callback")
                    logger.info("Closing socket due to heartbeat timeout")
                    await self.adapter.close()

                return

    async def _send_with_cid(
        self, message: realtime_pb2.Envelope, timeout_ms: int | None = None
    ) -> realtime_pb2.Envelope | dict[str, Any] | None:
        """
        Send message with command ID and wait for response.
        Matches TypeScript implementation pattern.

        Args:
            message: Message to send (will have cid added)
            timeout_ms: Timeout in milliseconds (defaults to self.send_timeout_ms)

        Returns:
            Response from server

        Raises:
            TimeoutError: If the server does not respond in time
            SocketNotConnectedError: If the socket is not connected, or the
                connection is lost while waiting
            ServerError: If the server returns an error
        """
        if not self.adapter.is_open():
            raise SocketNotConnectedError(
                "Socket connection has not been established yet."
            )

        loop = asyncio.get_event_loop()
        cid = self.generate_cid()
        message.cid = cid

        executor = PromiseExecutor(loop)
        self.cids[cid] = executor

        timeout_ms = timeout_ms or self.send_timeout_ms

        def on_timeout():
            """Called when timeout occurs"""
            logger.warning(
                f"Timeout waiting for response with cid: {cid} (waited {timeout_ms}ms)"
            )
            executor.reject(
                TimeoutError(f"Request with cid {cid} timed out after {timeout_ms}ms")
            )

        executor.set_timeout(timeout_ms / 1000, on_timeout)

        try:
            await self.adapter.send(message)
            result = await executor.future

            return result

        except Exception as e:
            logger.error(f"Error with message cid {cid}: {e}")
            raise

        finally:
            self._cleanup_cid(cid, executor)

    async def _emit_event_from_envelope(self, envelope: realtime_pb2.Envelope) -> None:
        """
        Parse the envelope and emit the appropriate event.

        Args:
            envelope: The protobuf envelope to parse
        """

        field_name = envelope.WhichOneof("message")
        if field_name:
            protobuf_payload = envelope.__getattribute__(field_name)

            pydantic_payload = convert_envelope_to_pydantic(
                field_name, protobuf_payload
            )

            logger.debug(
                "Emitting event: %s with payload: %s", field_name, pydantic_payload
            )

            await self.event_manager.emit(field_name, pydantic_payload)

    async def _send_envelope_with_field(
        self,
        field_name: str,
        message: google.protobuf.message.Message,
        timeout_ms: int | None = None,
    ) -> realtime_pb2.Envelope | None:
        """
        Generic method to send an envelope with a specific field set.

        Args:
            field_name: Name of the field to set in the envelope
            message: Protobuf message to attach to the envelope
            timeout_ms: Optional timeout in milliseconds

        Returns:
            Response envelope from server
        """
        envelope = realtime_pb2.Envelope()
        getattr(envelope, field_name).CopyFrom(message)
        return await self._send_with_cid(envelope, timeout_ms)

    async def _send_api_request(
        self,
        api_name: str,
        body: bytes,
        timeout_ms: int | None = None,
    ) -> bytes:
        api_index = API_NAME_INDEX.get(api_name)
        if api_index is None:
            raise ValueError(f"Unknown API: {api_name}")

        api_request = realtime_pb2.ApiRequestEvent(
            api_index=api_index,
            api_name=api_name,
            body=body,
        )
        response = await self._send_envelope_with_field(
            "api_request_event", api_request, timeout_ms
        )

        if isinstance(response, dict) and response.get("api_response"):
            return response["body"]

        logger.debug(f"API response: {response}")
        raise UnexpectedResponseError(
            f"Server did not return an {api_name} API response."
        )

    def _handle_response(
        self,
        response: realtime_pb2.Envelope | None,
        field_name: str,
        model_class: type[T],
        error_message: str,
    ) -> T:
        """
        Generic method to handle protobuf response and convert to Pydantic model.

        Args:
            response: Envelope response from server
            field_name: Expected field name in the response
            model_class: Pydantic model class to validate against
            error_message: Error message to raise if validation fails

        Returns:
            Validated Pydantic model instance

        Raises:
            Exception: If response doesn't contain expected field
        """
        if response and response.HasField(field_name):
            payload = getattr(response, field_name)
            payload_dict = json_format.MessageToDict(
                payload, preserving_proto_field_name=True
            )
            return model_class.model_validate(payload_dict)

        logger.debug(f"Response: {response}")
        raise UnexpectedResponseError(error_message)

    async def join_clan_chat(self, clan_id: int) -> realtime_pb2.ClanJoin:
        """
        Join a clan chat.

        Args:
            clan_id: Clan ID to join
        """

        envelope = realtime_pb2.Envelope()
        clan_join = realtime_pb2.ClanJoin(clan_id=clan_id)
        envelope.clan_join.CopyFrom(clan_join)

        await self._send_with_cid(envelope)
        return clan_join

    async def join_chat(
        self,
        clan_id: int,
        channel_id: int,
        channel_type: int,
        is_public: bool = True,
    ) -> realtime_pb2.ChannelJoin:
        """
        Join a channel chat.

        Args:
            clan_id: Clan ID
            channel_id: Channel ID to join
            channel_type: Type of the channel
            is_public: Whether the channel is public

        Returns:
            ChannelJoin message
        """
        envelope = realtime_pb2.Envelope()
        channel_join = realtime_pb2.ChannelJoin(
            clan_id=clan_id,
            channel_id=channel_id,
            channel_type=channel_type,
            is_public=is_public,
        )
        envelope.channel_join.CopyFrom(channel_join)

        await self._send_with_cid(envelope)
        self._joined_channels[channel_id] = {
            "clan_id": clan_id,
            "channel_id": channel_id,
            "channel_type": channel_type,
            "is_public": is_public,
        }
        return channel_join

    async def rejoin_channels(self) -> None:
        """
        Join again every channel joined on a previous connection.

        The server forgets channel joins when the connection drops. A channel the
        server refuses is logged and forgotten; a lost connection is raised.
        """

        async def rejoin(channel: dict[str, Any]) -> None:
            try:
                await self.join_chat(**channel)
            except ServerError as e:
                logger.warning(f"Could not rejoin channel {channel['channel_id']}: {e}")
                self._joined_channels.pop(channel["channel_id"], None)

        async with asyncio.TaskGroup() as tg:
            for channel in list(self._joined_channels.values()):
                tg.create_task(rejoin(channel))

    async def write_chat_message(
        self,
        clan_id: int,
        channel_id: int,
        mode: int,
        is_public: bool,
        content: Any,
        mentions: list[ApiMessageMention] | None = None,
        attachments: list[ApiMessageAttachment] | None = None,
        references: list[ApiMessageRef] | None = None,
        anonymous_message: bool | None = None,
        mention_everyone: bool | None = None,
        avatar: str | None = None,
        code: int | None = None,
        topic_id: int | None = None,
    ) -> ChannelMessageAck:
        """
        Write a message to a channel.

        Args:
            clan_id: Clan ID
            channel_id: Channel ID to send message to
            mode: Channel mode
            is_public: Whether the channel is public
            content: Message content (can be string or dict)
            mentions: Optional list of message mentions
            attachments: Optional list of message attachments
            references: Optional list of message references
            anonymous_message: Whether to send as anonymous
            mention_everyone: Whether to mention everyone
            avatar: Avatar URL for the message
            code: Message code
            topic_id: Topic ID for threaded messages

        Returns:
            ChannelMessageAck: Acknowledgement of the sent message

        Raises:
            Exception: If sending fails
        """
        channel_message_send = ChannelMessageBuilder.build(
            clan_id=clan_id,
            channel_id=channel_id,
            mode=mode,
            is_public=is_public,
            content=content,
            mentions=mentions,
            attachments=attachments,
            references=references,
            anonymous_message=anonymous_message,
            mention_everyone=mention_everyone,
            avatar=avatar,
            code=code,
            topic_id=topic_id,
        )

        response = await self._send_envelope_with_field(
            "channel_message_send", channel_message_send
        )
        return self._handle_response(
            response,
            "channel_message_ack",
            ChannelMessageAck,
            "Server did not return a channel_message_send acknowledgement.",
        )

    async def update_chat_message(
        self,
        clan_id: int,
        channel_id: int,
        mode: int,
        is_public: bool,
        message_id: int,
        content: ChannelMessageContent,
        mentions: list[ApiMessageMention] | None = None,
        attachments: list[ApiMessageAttachment] | None = None,
        hide_editted: bool = False,
        topic_id: int | None = None,
        is_update_msg_topic: bool | None = None,
    ) -> ChannelMessageAck:
        """
        Update a previously sent channel message.

        Args:
            clan_id: Clan ID
            channel_id: Channel ID where the message exists
            mode: Channel mode
            is_public: Whether the channel is public
            message_id: Identifier of the message to update
            content: Updated message content
            mentions: Updated mentions list
            attachments: Updated attachments list
            hide_editted: Whether to suppress the edited indicator
            topic_id: Topic ID for threaded messages
            is_update_msg_topic: Whether to update the topic metadata

        Returns:
            ChannelMessageAck acknowledging the update
        """

        channel_message_update = ChannelMessageUpdateBuilder.build(
            clan_id=clan_id,
            channel_id=channel_id,
            mode=mode,
            is_public=is_public,
            message_id=message_id,
            content=content,
            mentions=mentions,
            attachments=attachments,
            hide_editted=hide_editted,
            topic_id=topic_id,
            is_update_msg_topic=is_update_msg_topic,
        )

        response_body = await self._send_api_request(
            "UpdateChannelMessage",
            channel_message_update.SerializeToString(),
        )
        updated = realtime_pb2.ChannelMessageUpdate()
        updated.ParseFromString(response_body)
        return ChannelMessageAck(
            channel_id=channel_id or updated.channel_id,
            mode=mode,
            message_id=message_id or updated.message_id,
            code=1,
            username="",
            create_time="",
            update_time="",
            persistence=False,
            clan_id=clan_id or updated.clan_id,
            is_public=is_public,
        )

    async def write_message_reaction(
        self,
        id: int,
        clan_id: int,
        channel_id: int,
        mode: int,
        is_public: bool,
        message_id: int,
        emoji_id: int,
        emoji: str,
        count: int,
        message_sender_id: int,
        action_delete: bool = False,
    ) -> ApiMessageReaction:
        """
        Send a reaction event for a channel message.

        Args:
            id: Identifier of the reaction payload
            clan_id: Clan ID containing the channel
            channel_id: Channel ID containing the message
            mode: Channel mode
            is_public: Whether the channel is public
            message_id: Message identifier to react to
            emoji_id: Emoji identifier
            emoji: Emoji short name
            count: Emoji count
            message_sender_id: Original message sender identifier
            action_delete: Whether to remove the reaction

        Returns:
            ApiMessageReaction acknowledgement from the server.
        """

        message_reaction = MessageReactionBuilder.build(
            id=id,
            clan_id=clan_id,
            channel_id=channel_id,
            mode=mode,
            is_public=is_public,
            message_id=message_id,
            emoji_id=emoji_id,
            emoji=emoji,
            count=count,
            message_sender_id=message_sender_id,
            action_delete=action_delete,
        )

        response = await self._send_envelope_with_field(
            "message_reaction_event", message_reaction
        )
        return self._handle_response(
            response,
            "message_reaction_event",
            ApiMessageReaction,
            "Server did not return a message_reaction_event acknowledgement.",
        )

    async def write_ephemeral_message(
        self,
        receiver_ids: list[int],
        clan_id: int,
        channel_id: int,
        mode: int,
        is_public: bool,
        content: Any,
        mentions: list[ApiMessageMention] | None = None,
        attachments: list[ApiMessageAttachment] | None = None,
        references: list[ApiMessageRef] | None = None,
        anonymous_message: bool | None = None,
        mention_everyone: bool | None = None,
        avatar: str | None = None,
        code: int | None = None,
        topic_id: int | None = None,
        message_id: int | None = None,
    ) -> ChannelMessageAck:
        # The server stores the id it is given; without one the message gets id 0 and
        # can never be edited or deleted.
        if not message_id:
            message_id = generate_snowflake_id()

        ephemeral_message_send = EphemeralMessageBuilder.build(
            receiver_ids=receiver_ids,
            clan_id=clan_id,
            channel_id=channel_id,
            mode=mode,
            is_public=is_public,
            content=content,
            mentions=mentions,
            attachments=attachments,
            references=references,
            anonymous_message=anonymous_message,
            mention_everyone=mention_everyone,
            avatar=avatar,
            code=code,
            topic_id=topic_id,
            message_id=message_id,
        )

        response = await self._send_envelope_with_field(
            "ephemeral_message_send", ephemeral_message_send
        )
        ack = self._handle_response(
            response,
            "channel_message",
            ChannelMessageAck,
            "Server did not return an ephemeral_message_send acknowledgement.",
        )
        if not ack.message_id:
            ack.message_id = message_id
        return ack

    async def leave_chat(
        self,
        clan_id: int,
        channel_id: int,
        channel_type: int,
        is_public: bool,
    ) -> None:
        """
        Leave a channel chat.

        Args:
            clan_id: Clan ID
            channel_id: Channel ID to leave
            channel_type: Type of the channel
            is_public: Whether the channel is public
        """
        envelope = realtime_pb2.Envelope()
        channel_leave = realtime_pb2.ChannelLeave(
            clan_id=clan_id,
            channel_id=channel_id,
            channel_type=channel_type,
            is_public=is_public,
        )
        envelope.channel_leave.CopyFrom(channel_leave)
        self._joined_channels.pop(channel_id, None)
        await self._send_with_cid(envelope)

    async def remove_chat_message(
        self,
        clan_id: int,
        channel_id: int,
        mode: int,
        is_public: bool,
        message_id: int,
        topic_id: int | None = None,
    ) -> ChannelMessageAck:
        """
        Remove/delete a message from a channel.

        Args:
            clan_id: Clan ID
            channel_id: Channel ID where the message exists
            mode: Channel mode
            is_public: Whether the channel is public
            message_id: ID of the message to remove
            topic_id: Optional topic ID for threaded messages

        Returns:
            ChannelMessageAck: Acknowledgement of the deletion
        """
        channel_message_remove = realtime_pb2.ChannelMessageRemove(
            clan_id=clan_id,
            channel_id=channel_id,
            mode=mode,
            is_public=is_public,
            message_id=message_id,
        )
        if topic_id:
            channel_message_remove.topic_id = topic_id

        response_body = await self._send_api_request(
            "DeleteChannelMessage",
            channel_message_remove.SerializeToString(),
        )
        removed = realtime_pb2.ChannelMessageRemove()
        removed.ParseFromString(response_body)

        return ChannelMessageAck(
            channel_id=channel_id or removed.channel_id,
            mode=mode,
            message_id=message_id or removed.message_id,
            code=2,
            username="",
            create_time="",
            update_time="",
            persistence=False,
            clan_id=clan_id or removed.clan_id,
            is_public=is_public,
        )

    async def write_message_typing(
        self,
        clan_id: int,
        channel_id: int,
        mode: int,
        is_public: bool,
    ) -> Any:
        """
        Send typing indicator to a channel.

        Args:
            clan_id: Clan ID
            channel_id: Channel ID where user is typing
            mode: Channel mode
            is_public: Whether the channel is public

        Returns:
            MessageTypingEvent acknowledgement
        """
        envelope = realtime_pb2.Envelope()
        message_typing = realtime_pb2.MessageTypingEvent(
            clan_id=clan_id,
            channel_id=channel_id,
            mode=mode,
            is_public=is_public,
        )
        envelope.message_typing_event.CopyFrom(message_typing)
        response = await self._send_with_cid(envelope)

        if response and response.HasField("message_typing_event"):
            return json_format.MessageToDict(response.message_typing_event)
        return None

    async def write_last_seen_message(
        self,
        clan_id: int,
        channel_id: int,
        mode: int,
        message_id: int,
        timestamp_seconds: int,
    ) -> Any:
        """
        Mark a message as last seen/read.

        Args:
            clan_id: Clan ID
            channel_id: Channel ID where the message exists
            mode: Channel mode
            message_id: ID of the last seen message
            timestamp_seconds: Timestamp when the message was seen

        Returns:
            LastSeenMessageEvent acknowledgement
        """
        envelope = realtime_pb2.Envelope()
        last_seen = realtime_pb2.LastSeenMessageEvent(
            clan_id=clan_id,
            channel_id=channel_id,
            mode=mode,
            message_id=message_id,
            timestamp_seconds=timestamp_seconds,
        )
        envelope.last_seen_message_event.CopyFrom(last_seen)
        response = await self._send_with_cid(envelope)

        if response and response.HasField("last_seen_message_event"):
            return json_format.MessageToDict(response.last_seen_message_event)
        return None

    async def write_last_pin_message(
        self,
        clan_id: int,
        channel_id: int,
        mode: int,
        is_public: bool,
        message_id: int,
        timestamp_seconds: int,
        operation: int,
    ) -> Any:
        """
        Pin or unpin a message in a channel.

        Args:
            clan_id: Clan ID
            channel_id: Channel ID where the message exists
            mode: Channel mode
            is_public: Whether the channel is public
            message_id: ID of the message to pin/unpin
            timestamp_seconds: Timestamp of the operation
            operation: 1 for pin, 0 for unpin

        Returns:
            LastPinMessageEvent acknowledgement
        """
        envelope = realtime_pb2.Envelope()
        last_pin = realtime_pb2.LastPinMessageEvent(
            clan_id=clan_id,
            channel_id=channel_id,
            mode=mode,
            is_public=is_public,
            message_id=message_id,
            timestamp_seconds=timestamp_seconds,
            operation=operation,
        )
        envelope.last_pin_message_event.CopyFrom(last_pin)
        response = await self._send_with_cid(envelope)

        if response and response.HasField("last_pin_message_event"):
            return json_format.MessageToDict(response.last_pin_message_event)
        return None

    async def write_custom_status(
        self,
        clan_id: int,
        status: str,
    ) -> Any:
        """
        Set a custom status for a clan.

        Args:
            clan_id: Clan ID to set status for
            status: Custom status text

        Returns:
            CustomStatusEvent acknowledgement
        """
        envelope = realtime_pb2.Envelope()
        custom_status = realtime_pb2.CustomStatusEvent(
            clan_id=clan_id,
            status=status,
        )
        envelope.custom_status_event.CopyFrom(custom_status)
        response = await self._send_with_cid(envelope)

        if response and response.HasField("custom_status_event"):
            return json_format.MessageToDict(response.custom_status_event)
        return None

    async def write_voice_joined(
        self,
        id: str,
        clan_id: int,
        clan_name: str,
        voice_channel_id: int,
        voice_channel_label: str,
        participant: str,
        last_screenshot: str = "",
    ) -> Any:
        """
        Notify that a user joined a voice channel.

        Args:
            id: Event ID
            clan_id: Clan ID
            clan_name: Clan name
            voice_channel_id: Voice channel ID
            voice_channel_label: Voice channel name/label
            participant: Participant user ID
            last_screenshot: Optional screenshot URL

        Returns:
            VoiceJoinedEvent acknowledgement
        """
        envelope = realtime_pb2.Envelope()
        voice_joined = realtime_pb2.VoiceJoinedEvent(
            id=id,
            clan_id=clan_id,
            clan_name=clan_name,
            voice_channel_id=voice_channel_id,
            voice_channel_label=voice_channel_label,
            participant=participant,
            last_screenshot=last_screenshot,
        )
        envelope.voice_joined_event.CopyFrom(voice_joined)
        response = await self._send_with_cid(envelope)

        if response and response.HasField("voice_joined_event"):
            return json_format.MessageToDict(response.voice_joined_event)
        return None

    async def write_voice_leaved(
        self,
        id: str,
        clan_id: int,
        voice_channel_id: int,
        voice_user_id: int,
    ) -> Any:
        """
        Notify that a user left a voice channel.

        Args:
            id: Event ID
            clan_id: Clan ID
            voice_channel_id: Voice channel ID
            voice_user_id: User ID who left

        Returns:
            VoiceLeavedEvent acknowledgement
        """
        envelope = realtime_pb2.Envelope()
        voice_leaved = realtime_pb2.VoiceLeavedEvent(
            id=id,
            clan_id=clan_id,
            voice_channel_id=voice_channel_id,
            voice_user_id=voice_user_id,
        )
        envelope.voice_leaved_event.CopyFrom(voice_leaved)
        response = await self._send_with_cid(envelope)

        if response and response.HasField("voice_leaved_event"):
            return json_format.MessageToDict(response.voice_leaved_event)
        return None

    async def check_duplicate_clan_name(self, clan_name: str) -> dict[str, Any]:
        """
        Check if a clan name already exists.

        Args:
            clan_name: The clan name to check

        Returns:
            ClanNameExistedEvent with exists status
        """
        envelope = realtime_pb2.Envelope()
        clan_name_check = realtime_pb2.CheckNameExistedEvent(name=clan_name)
        envelope.check_name_existed_event.CopyFrom(clan_name_check)
        response = await self._send_with_cid(envelope)

        if response and response.HasField("check_name_existed_event"):
            return json_format.MessageToDict(response.check_name_existed_event)
        return None

    async def _query(
        self,
        api_name: str,
        response_class: type[google.protobuf.message.Message],
        request: google.protobuf.message.Message | None = None,
    ) -> Any:
        """
        Call an API over the socket and decode its response.

        Args:
            api_name: Name of the API, a key of ``API_NAME_INDEX``
            response_class: Protobuf class of the response
            request: Protobuf request, None for an empty request

        Returns:
            The decoded protobuf response

        Raises:
            ServerError: If the server refuses the request
        """
        body = request.SerializeToString() if request else b""
        response = response_class()
        response.ParseFromString(await self._send_api_request(api_name, body))
        return response

    async def list_clan_emoji_by_clan_id(self, clan_id: int) -> dict[str, Any]:
        """
        List all emojis for a specific clan.

        Args:
            clan_id: The clan ID

        Returns:
            Dict with an ``emoji_list`` key; 64-bit IDs are strings

        Raises:
            ServerError: If the server refuses the request, as it may for bots
        """
        response = await self._query(
            "GetListEmojisByUserId", api_pb2.EmojiListedResponse
        )
        return {
            "emoji_list": [
                _to_dict(emoji)
                for emoji in response.emoji_list
                if emoji.clan_id == int(clan_id)
            ]
        }

    async def list_channel_by_user_id(self) -> dict[str, Any]:
        """
        List all channels for the current user.

        Returns:
            Dict with a ``channeldesc`` key; 64-bit IDs are strings

        Raises:
            ServerError: If the server refuses the request, as it may for bots
        """
        response = await self._query("ListChannelByUserId", api_pb2.ChannelDescList)
        return {"channeldesc": [_to_dict(channel) for channel in response.channeldesc]}

    async def hashtag_dm_list(self, user_ids: list[str], limit: int) -> dict[str, Any]:
        """
        Get hashtag DM list.

        Args:
            user_ids: List of user IDs
            limit: Maximum number of results

        Raises:
            NotImplementedError: Always, the server no longer has this query
        """
        raise NotImplementedError(
            "The server has no hashtag DM query, use list_channel_by_user_id()"
        )

    async def list_clan_stickers_by_clan_id(self, clan_id: int) -> dict[str, Any]:
        """
        List all stickers for a specific clan.

        Args:
            clan_id: The clan ID

        Returns:
            Dict with a ``stickers`` key; 64-bit IDs are strings

        Raises:
            ServerError: If the server refuses the request, as it may for bots
        """
        response = await self._query(
            "GetListStickersByUserId", api_pb2.StickerListedResponse
        )
        return {
            "stickers": [
                _to_dict(sticker)
                for sticker in response.stickers
                if sticker.clan_id == int(clan_id)
            ]
        }

    async def get_notification_channel_setting(self, channel_id: int) -> dict[str, Any]:
        """
        Get notification settings for a channel.

        Args:
            channel_id: The channel ID

        Returns:
            Dict of the ``NotificationUserChannel`` fields; 64-bit IDs are strings

        Raises:
            ServerError: If the server refuses the request, as it may for bots
        """
        return _to_dict(
            await self._query(
                "GetNotificationChannel",
                api_pb2.NotificationUserChannel,
                api_pb2.NotificationChannel(channel_id=channel_id),
            )
        )

    async def get_notification_category_setting(
        self, category_id: int
    ) -> dict[str, Any]:
        """
        Get notification settings for a category.

        Args:
            category_id: The category ID

        Returns:
            Dict of the ``NotificationUserChannel`` fields; 64-bit IDs are strings

        Raises:
            ServerError: If the server refuses the request, as it may for bots
        """
        return _to_dict(
            await self._query(
                "GetNotificationCategory",
                api_pb2.NotificationUserChannel,
                api_pb2.DefaultNotificationCategory(category_id=category_id),
            )
        )

    async def get_notification_clan_setting(self, clan_id: int) -> dict[str, Any]:
        """
        Get notification settings for a clan.

        Args:
            clan_id: The clan ID

        Returns:
            Dict of the ``NotificationSetting`` fields; 64-bit IDs are strings

        Raises:
            ServerError: If the server refuses the request, as it may for bots
        """
        return _to_dict(
            await self._query(
                "GetNotificationClan",
                api_pb2.NotificationSetting,
                api_pb2.NotificationClan(clan_id=clan_id),
            )
        )

    async def get_notification_react_message(self, channel_id: int) -> dict[str, Any]:
        """
        Get notification settings for message reactions.

        Args:
            channel_id: The channel ID

        Raises:
            NotImplementedError: Always, the server does not expose this query
        """
        raise NotImplementedError("The server does not expose this query")

    async def update_status(self, status: str | None = None) -> None:
        """
        Update the user's online status.

        Args:
            status: Optional status string. If None, user appears offline.

        Raises:
            SocketNotConnectedError: If the socket is not connected
        """
        if not self.adapter.is_open():
            raise SocketNotConnectedError("Socket is not connected.")

        envelope = realtime_pb2.Envelope()
        envelope.status_update.SetInParent()
        if status is not None:
            envelope.status_update.status.value = status
        # The server does not acknowledge status updates.
        await self.adapter.send(envelope)
