# OMNI Bus
# Copyright (c) 2026 LuckkMaker
# SPDX-License-Identifier: MIT
"""通用流式数据面：/ws/stream 端点与有界 StreamHub。

设计要点（协议详情见 docs/protocol.md §4.1）：
- 与旧 /ws 广播完全隔离；只有显式订阅的连接收到数据。
- 二进制批次帧：28B little-endian 固定头 + UTF-8 session/channel + payload。
- 每连接有界队列（批次数 + 编码帧字节数），满了丢最旧、保留最新。
- publish 可被后台线程调用：只做校验/序号/编码/调度，不 await socket。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import struct
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

STREAM_PROTOCOL_VERSION = 1
STREAM_MAGIC = b"OMS1"
STREAM_FRAME_DATA = 1
STREAM_HEADER_STRUCT = struct.Struct("<4sBBHIQHHI")
STREAM_HEADER_SIZE = STREAM_HEADER_STRUCT.size
assert STREAM_HEADER_SIZE == 28

STREAM_MAX_ID_BYTES = 128
STREAM_MAX_BATCH_BYTES = 1024 * 1024
STREAM_QUEUE_CAPACITY_BATCHES = 128
STREAM_QUEUE_MAX_BYTES = 4 * 1024 * 1024

_U32_MAX = 0xFFFFFFFF
_U64_MAX = 0xFFFFFFFFFFFFFFFF


def _identifier_bytes(name: str, value: str, max_id_bytes: int) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    if "/" in value or "*" in value:
        raise ValueError(f"{name} must not contain '/' or '*'")
    encoded = value.encode("utf-8")
    if len(encoded) > max_id_bytes:
        raise ValueError(f"{name} exceeds {max_id_bytes} UTF-8 bytes")
    return encoded


def encode_stream_frame(
    session: str,
    channel: str,
    seq: int,
    timestamp_ns: int,
    payload: bytes,
) -> bytes:
    """编码一条 DATA 批次帧（§4.1）。校验失败抛 ValueError/TypeError。"""
    session_bytes = _identifier_bytes("session", session, STREAM_MAX_ID_BYTES)
    channel_bytes = _identifier_bytes("channel", channel, STREAM_MAX_ID_BYTES)
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise TypeError("payload must be bytes-like")
    payload_bytes = bytes(payload)
    if len(payload_bytes) > STREAM_MAX_BATCH_BYTES:
        raise ValueError(f"payload exceeds {STREAM_MAX_BATCH_BYTES} bytes")
    if not isinstance(seq, int) or isinstance(seq, bool) or not (0 <= seq <= _U32_MAX):
        raise ValueError("seq must be an unsigned 32-bit integer")
    if (
        not isinstance(timestamp_ns, int)
        or isinstance(timestamp_ns, bool)
        or not (0 <= timestamp_ns <= _U64_MAX)
    ):
        raise ValueError("timestamp_ns must be an unsigned 64-bit integer")
    header = STREAM_HEADER_STRUCT.pack(
        STREAM_MAGIC,
        STREAM_PROTOCOL_VERSION,
        STREAM_FRAME_DATA,
        0,  # flags: reserved 0 in v1
        seq,
        timestamp_ns,
        len(session_bytes),
        len(channel_bytes),
        len(payload_bytes),
    )
    return header + session_bytes + channel_bytes + payload_bytes


def decode_stream_frame(frame: bytes) -> dict[str, Any]:
    """解码 DATA 帧（测试/工具用）；格式错误抛 ValueError。"""
    if not isinstance(frame, (bytes, bytearray, memoryview)):
        raise TypeError("frame must be bytes-like")
    data = bytes(frame)
    if len(data) < STREAM_HEADER_SIZE:
        raise ValueError("frame shorter than header")
    magic, version, frame_type, flags, seq, timestamp_ns, session_len, channel_len, payload_len = (
        STREAM_HEADER_STRUCT.unpack_from(data, 0)
    )
    if magic != STREAM_MAGIC:
        raise ValueError("bad magic")
    if version != STREAM_PROTOCOL_VERSION:
        raise ValueError(f"unsupported stream protocol version: {version}")
    if session_len == 0 or channel_len == 0:
        raise ValueError("empty session/channel")
    if session_len > STREAM_MAX_ID_BYTES or channel_len > STREAM_MAX_ID_BYTES:
        raise ValueError("session/channel too long")
    if payload_len > STREAM_MAX_BATCH_BYTES:
        raise ValueError("payload length exceeds limit")
    expected = STREAM_HEADER_SIZE + session_len + channel_len + payload_len
    if len(data) != expected:
        raise ValueError("frame length does not match header")
    offset = STREAM_HEADER_SIZE
    try:
        session = data[offset : offset + session_len].decode("utf-8")
        offset += session_len
        channel = data[offset : offset + channel_len].decode("utf-8")
        offset += channel_len
    except UnicodeDecodeError as exc:
        raise ValueError("invalid UTF-8 session/channel") from exc
    if not session or not channel or "/" in session or "/" in channel or "*" in session or "*" in channel:
        raise ValueError("invalid session/channel identifier")
    return {
        "magic": magic,
        "version": version,
        "frame_type": frame_type,
        "flags": flags,
        "seq": seq,
        "timestamp_ns": timestamp_ns,
        "session": session,
        "channel": channel,
        "payload": data[offset : offset + payload_len],
    }


def _validate_topic_pattern(pattern: str, max_id_bytes: int) -> str:
    if not isinstance(pattern, str) or pattern.count("/") != 1:
        raise ValueError("topic must be '<session>/<channel>'")
    session_part, channel_part = pattern.split("/", 1)
    if not session_part or not channel_part:
        raise ValueError("topic segments must be non-empty")
    for part in (session_part, channel_part):
        if part == "*":
            continue
        if "*" in part:
            raise ValueError("only whole-segment '*' wildcards are supported")
        if part in (".", "..") or "/" in part:
            raise ValueError("invalid topic segment")
        if len(part.encode("utf-8")) > max_id_bytes:
            raise ValueError(f"topic segment exceeds {max_id_bytes} UTF-8 bytes")
    return pattern


def _topic_matches(pattern: str, session: str, channel: str) -> bool:
    session_part, channel_part = pattern.split("/", 1)
    return (session_part == "*" or session_part == session) and (
        channel_part == "*" or channel_part == channel
    )


class _Connection:
    def __init__(self, connection_id: int, websocket: WebSocket):
        self.id = connection_id
        self.websocket = websocket
        self.queue: deque[bytes] = deque()
        self.queued_bytes = 0
        self.dropped_batches = 0
        self.dropped_bytes = 0
        self.subscriptions: set[str] = set()
        self.send_lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.closed = False
        self.writer_task: asyncio.Task[None] | None = None


class StreamHub:
    """有界流式发布/订阅中心（无 producer 领域知识）。"""

    def __init__(
        self,
        *,
        queue_capacity_batches: int = STREAM_QUEUE_CAPACITY_BATCHES,
        queue_max_bytes: int = STREAM_QUEUE_MAX_BYTES,
        max_batch_bytes: int = STREAM_MAX_BATCH_BYTES,
        max_id_bytes: int = STREAM_MAX_ID_BYTES,
    ):
        for name, value in (
            ("queue_capacity_batches", queue_capacity_batches),
            ("queue_max_bytes", queue_max_bytes),
            ("max_id_bytes", max_id_bytes),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not isinstance(max_batch_bytes, int) or isinstance(max_batch_bytes, bool) or max_batch_bytes < 0:
            raise ValueError("max_batch_bytes must be a non-negative integer")
        if max_batch_bytes > STREAM_MAX_BATCH_BYTES:
            raise ValueError(f"max_batch_bytes must not exceed {STREAM_MAX_BATCH_BYTES}")
        if max_id_bytes > STREAM_MAX_ID_BYTES:
            raise ValueError(f"max_id_bytes must not exceed {STREAM_MAX_ID_BYTES}")
        max_frame = STREAM_HEADER_SIZE + 2 * max_id_bytes + max_batch_bytes
        if max_frame > queue_max_bytes:
            raise ValueError("queue_max_bytes must fit a maximum legal encoded frame")
        self.queue_capacity_batches = queue_capacity_batches
        self.queue_max_bytes = queue_max_bytes
        self.max_batch_bytes = max_batch_bytes
        self.max_id_bytes = max_id_bytes
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self._connections: dict[int, _Connection] = {}
        self._next_connection_id = 1
        self._next_seq: dict[tuple[str, str], int] = {}

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def connection_count(self) -> int:
        return len(self._connections)

    def publish(
        self,
        session: str,
        channel: str,
        payload: bytes,
        *,
        timestamp_ns: int | None = None,
    ) -> int:
        """线程安全、非阻塞地发布一批数据；返回该 (session, channel) 的 seq。"""
        _identifier_bytes("session", session, self.max_id_bytes)
        _identifier_bytes("channel", channel, self.max_id_bytes)
        if not isinstance(payload, (bytes, bytearray, memoryview)):
            raise TypeError("payload must be bytes-like")
        payload_bytes = bytes(payload)
        if len(payload_bytes) > self.max_batch_bytes:
            raise ValueError(f"payload exceeds {self.max_batch_bytes} bytes")
        if timestamp_ns is None:
            timestamp_ns = time.time_ns()
        if (
            not isinstance(timestamp_ns, int)
            or isinstance(timestamp_ns, bool)
            or not (0 <= timestamp_ns <= _U64_MAX)
        ):
            raise ValueError("timestamp_ns must be an unsigned 64-bit integer")
        loop = self._loop
        if loop is None or loop.is_closed():
            raise RuntimeError("StreamHub loop is not set or is closed")

        key = (session, channel)
        with self._lock:
            seq = self._next_seq.get(key, 0) + 1
            if seq > _U32_MAX:
                seq = 1
            self._next_seq[key] = seq
            frame = encode_stream_frame(session, channel, seq, timestamp_ns, payload_bytes)

        try:
            loop.call_soon_threadsafe(self._fanout, session, channel, frame)
        except RuntimeError:
            # loop 在检查后被关闭：批次已分配 seq，但不再投递。
            pass
        return seq

    def _fanout(self, session: str, channel: str, frame: bytes) -> None:
        """在事件循环线程中把同一编码帧投递给匹配订阅的连接（不 await）。"""
        for conn in list(self._connections.values()):
            if conn.closed:
                continue
            if any(_topic_matches(pattern, session, channel) for pattern in conn.subscriptions):
                self._enqueue(conn, frame)

    def _enqueue(self, conn: _Connection, frame: bytes) -> None:
        while conn.queue and (
            len(conn.queue) >= self.queue_capacity_batches
            or conn.queued_bytes + len(frame) > self.queue_max_bytes
        ):
            dropped = conn.queue.popleft()
            conn.queued_bytes -= len(dropped)
            conn.dropped_batches += 1
            conn.dropped_bytes += len(dropped)
        # 构造器保证合法最大单帧 <= queue_max_bytes，循环后一定有空间。
        conn.queue.append(frame)
        conn.queued_bytes += len(frame)
        conn.wake.set()

    async def _writer_loop(self, conn: _Connection) -> None:
        try:
            while not conn.closed:
                await conn.wake.wait()
                conn.wake.clear()
                while conn.queue and not conn.closed:
                    frame = conn.queue.popleft()
                    conn.queued_bytes -= len(frame)
                    async with conn.send_lock:
                        if conn.closed:
                            return
                        await conn.websocket.send_bytes(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            conn.closed = True
            with contextlib.suppress(Exception):
                await conn.websocket.close()

    async def _send_json(self, conn: _Connection, event: str, data: dict[str, Any]) -> None:
        message = json.dumps({"event": event, "data": data}, ensure_ascii=False, separators=(",", ":"))
        async with conn.send_lock:
            await conn.websocket.send_text(message)

    def _stats_payload(self, conn: _Connection, request_id: Any = None) -> dict[str, Any]:
        return {
            "request_id": request_id,
            "queued_batches": len(conn.queue),
            "queued_bytes": conn.queued_bytes,
            "dropped_batches": conn.dropped_batches,
            "dropped_bytes": conn.dropped_bytes,
            "subscriptions": sorted(conn.subscriptions),
            "queue_capacity_batches": self.queue_capacity_batches,
            "queue_max_bytes": self.queue_max_bytes,
        }

    def _parse_topics(self, topics: Any) -> list[str]:
        if not isinstance(topics, list) or not topics:
            raise ValueError("topics must be a non-empty list of patterns")
        return [_validate_topic_pattern(pattern, self.max_id_bytes) for pattern in topics]

    async def _send_error(
        self, conn: _Connection, request_id: Any, code: str, message: str
    ) -> None:
        await self._send_json(
            conn,
            "stream.error",
            {"request_id": request_id, "code": code, "message": message},
        )

    async def _handle_client_text(self, conn: _Connection, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except Exception:
            await self._send_error(conn, None, "invalid-json", "message must be a JSON object")
            return
        if not isinstance(payload, dict):
            await self._send_error(conn, None, "invalid-json", "message must be a JSON object")
            return
        request_id = payload.get("request_id")
        action = payload.get("action")
        if not isinstance(action, str):
            await self._send_error(conn, request_id, "invalid-action", "action must be a string")
            return

        if action == "stream.subscribe":
            try:
                topics = self._parse_topics(payload.get("topics"))
            except ValueError as exc:
                await self._send_error(conn, request_id, "invalid-topics", str(exc))
                return
            conn.subscriptions.update(topics)
            await self._send_json(
                conn,
                "stream.subscribed",
                {"request_id": request_id, "subscriptions": sorted(conn.subscriptions)},
            )
            return

        if action == "stream.unsubscribe":
            try:
                topics = self._parse_topics(payload.get("topics"))
            except ValueError as exc:
                await self._send_error(conn, request_id, "invalid-topics", str(exc))
                return
            conn.subscriptions.difference_update(topics)
            await self._send_json(
                conn,
                "stream.unsubscribed",
                {"request_id": request_id, "subscriptions": sorted(conn.subscriptions)},
            )
            return

        if action == "stream.stats":
            await self._send_json(conn, "stream.stats", self._stats_payload(conn, request_id))
            return

        if action == "stream.ping":
            await self._send_json(
                conn, "stream.pong", {"timestamp": datetime.now().isoformat()}
            )
            return

        await self._send_error(conn, request_id, "invalid-action", f"unknown action: {action}")

    async def handle_websocket(self, websocket: WebSocket) -> None:
        await websocket.accept()
        with self._lock:
            connection_id = self._next_connection_id
            self._next_connection_id += 1
        conn = _Connection(connection_id, websocket)
        conn.writer_task = asyncio.create_task(self._writer_loop(conn))
        self._connections[connection_id] = conn
        try:
            await self._send_json(
                conn,
                "stream.hello",
                {
                    "protocol": STREAM_PROTOCOL_VERSION,
                    "max_batch_bytes": self.max_batch_bytes,
                    "max_id_bytes": self.max_id_bytes,
                    "queue_capacity_batches": self.queue_capacity_batches,
                    "queue_max_bytes": self.queue_max_bytes,
                },
            )
            while True:
                raw = await websocket.receive_text()
                await self._handle_client_text(conn, raw)
        except WebSocketDisconnect:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            conn.closed = True
            self._connections.pop(connection_id, None)
            conn.queue.clear()
            conn.queued_bytes = 0
            if conn.writer_task is not None:
                conn.writer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await conn.writer_task


stream_hub = StreamHub()


__all__ = [
    "STREAM_PROTOCOL_VERSION",
    "STREAM_MAGIC",
    "STREAM_FRAME_DATA",
    "STREAM_HEADER_STRUCT",
    "STREAM_HEADER_SIZE",
    "STREAM_MAX_ID_BYTES",
    "STREAM_MAX_BATCH_BYTES",
    "STREAM_QUEUE_CAPACITY_BATCHES",
    "STREAM_QUEUE_MAX_BYTES",
    "encode_stream_frame",
    "decode_stream_frame",
    "StreamHub",
    "stream_hub",
]
