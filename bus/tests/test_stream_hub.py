"""StreamHub / /ws/stream 契约离线测试（不依赖硬件、真实端口、httpx/pytest）。

运行（仓库根）::

    .venv\\Scripts\\python.exe vendor\\omni-backend\\bus\\tests\\test_stream_hub.py
"""

from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import time
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.events import EventManager  # noqa: E402
from core.stream_hub import (  # noqa: E402
    STREAM_FRAME_DATA,
    STREAM_HEADER_SIZE,
    STREAM_HEADER_STRUCT,
    STREAM_MAGIC,
    STREAM_MAX_BATCH_BYTES,
    STREAM_PROTOCOL_VERSION,
    STREAM_QUEUE_CAPACITY_BATCHES,
    STREAM_QUEUE_MAX_BYTES,
    StreamHub,
    decode_stream_frame,
    encode_stream_frame,
)
from fastapi import WebSocketDisconnect  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: Any = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        failures.append(name)


class FakeWebSocket:
    """最小 WebSocket 假实现：脚本化 receive_text / 可阻塞 send_bytes。"""

    def __init__(self, *, gate_open: bool = True) -> None:
        self.accepted = False
        self.closed = False
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.sent_text: list[str] = []
        self.sent_binary: list[bytes] = []
        self.send_gate = asyncio.Event()
        self.send_started = asyncio.Event()
        if gate_open:
            self.send_gate.set()

    async def accept(self) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, BaseException):
            raise item
        if item is None:
            raise WebSocketDisconnect(code=1000)
        return item

    async def send_text(self, message: str) -> None:
        if self.closed:
            raise RuntimeError("closed")
        self.sent_text.append(message)

    async def send_bytes(self, frame: bytes) -> None:
        if self.closed:
            raise RuntimeError("closed")
        self.send_started.set()
        await self.send_gate.wait()
        self.sent_binary.append(frame)

    async def close(self) -> None:
        self.closed = True

    def push_json(self, value: Any) -> None:
        self.incoming.put_nowait(json.dumps(value))

    def push_raw(self, value: str) -> None:
        self.incoming.put_nowait(value)

    def disconnect(self) -> None:
        self.incoming.put_nowait(None)

    def events(self) -> list[dict[str, Any]]:
        result = []
        for text in self.sent_text:
            try:
                result.append(json.loads(text))
            except Exception:
                pass
        return result


async def wait_until(predicate, timeout: float = 2.0, label: str = "condition") -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return bool(predicate())


def test_encode_decode() -> None:
    print("[1] frame encode/decode")
    session = "serial:COM3:测试"
    channel = "raw"
    payload = b"\x00\x01\xff\x10abc"
    ts = 1_700_000_000_123_456_789
    frame = encode_stream_frame(session, channel, 42, ts, payload)
    check("header size 28", STREAM_HEADER_SIZE == 28 and STREAM_HEADER_STRUCT.size == 28)
    check("frame length", len(frame) == 28 + len(session.encode()) + len(channel.encode()) + len(payload))
    check("magic/version/type/flags", frame[:4] == b"OMS1" and frame[4] == 1 and frame[5] == 1 and struct.unpack_from("<H", frame, 6)[0] == 0)
    check("header little-endian fields", struct.unpack_from("<I", frame, 8)[0] == 42 and struct.unpack_from("<Q", frame, 12)[0] == ts)
    decoded = decode_stream_frame(frame)
    check("decode fields", decoded["version"] == 1 and decoded["frame_type"] == STREAM_FRAME_DATA and decoded["flags"] == 0 and decoded["seq"] == 42 and decoded["timestamp_ns"] == ts)
    check("decode ids/payload", decoded["session"] == session and decoded["channel"] == channel and decoded["payload"] == payload)

    empty = encode_stream_frame("s", "c", 1, 0, b"")
    check("empty payload legal", decode_stream_frame(empty)["payload"] == b"")
    for label, bad in [
        ("empty session", lambda: encode_stream_frame("", "c", 1, 0, b"x")),
        ("empty channel", lambda: encode_stream_frame("s", "", 1, 0, b"x")),
        ("slash session", lambda: encode_stream_frame("a/b", "c", 1, 0, b"x")),
        ("star channel", lambda: encode_stream_frame("s", "c*", 1, 0, b"x")),
        ("long id", lambda: encode_stream_frame("x" * 129, "c", 1, 0, b"x")),
        ("oversize payload", lambda: encode_stream_frame("s", "c", 1, 0, b"x" * (STREAM_MAX_BATCH_BYTES + 1))),
        ("bad seq", lambda: encode_stream_frame("s", "c", -1, 0, b"x")),
        ("bad timestamp", lambda: encode_stream_frame("s", "c", 1, -1, b"x")),
    ]:
        try:
            bad()
            check(label + " rejected", False)
        except (ValueError, TypeError):
            check(label + " rejected", True)

    for label, broken in [
        ("truncated header", frame[:10]),
        ("bad magic", b"BAD1" + frame[4:]),
        ("bad version", frame[:4] + bytes([2]) + frame[5:]),
        ("trailing bytes", frame + b"x"),
        ("payload truncated", frame[:-1]),
    ]:
        try:
            decode_stream_frame(broken)
            check(label + " decode rejected", False)
        except ValueError:
            check(label + " decode rejected", True)


async def test_hub_validation_and_protocol() -> None:
    print("[2] hub publish validation, hello/subscribe/routing/error/stats")
    hub = StreamHub()
    try:
        hub.publish("s", "c", b"x")
        check("publish without loop rejected", False)
    except RuntimeError:
        check("publish without loop rejected", True)
    hub.set_loop(asyncio.get_running_loop())
    for label, call in [
        ("empty session", lambda: hub.publish("", "c", b"x")),
        ("slash channel", lambda: hub.publish("s", "a/b", b"x")),
        ("oversize payload", lambda: hub.publish("s", "c", b"x" * (STREAM_MAX_BATCH_BYTES + 1))),
        ("bad timestamp", lambda: hub.publish("s", "c", b"x", timestamp_ns=-1)),
    ]:
        try:
            call()
            check("publish rejects " + label, False)
        except ValueError:
            check("publish rejects " + label, True)
    check("invalid publish does not advance seq", hub.publish("s", "c", b"a") == 1)

    ws_a = FakeWebSocket()
    ws_b = FakeWebSocket()
    task_a = asyncio.create_task(hub.handle_websocket(ws_a))
    task_b = asyncio.create_task(hub.handle_websocket(ws_b))
    try:
        await wait_until(lambda: len(ws_a.sent_text) >= 1 and len(ws_b.sent_text) >= 1)
        hello = ws_a.events()[0]
        check("hello event/protocol", hello.get("event") == "stream.hello" and hello["data"]["protocol"] == 1)
        check("hello limits", hello["data"]["max_batch_bytes"] == 1024 * 1024 and hello["data"]["max_id_bytes"] == 128 and hello["data"]["queue_capacity_batches"] == STREAM_QUEUE_CAPACITY_BATCHES and hello["data"]["queue_max_bytes"] == STREAM_QUEUE_MAX_BYTES)
        check("connection count", hub.connection_count == 2)

        ws_a.push_json({"action": "stream.subscribe", "request_id": 1, "topics": ["*/*"]})
        ws_b.push_json({"action": "stream.subscribe", "request_id": "b1", "topics": ["*/raw"]})
        await wait_until(lambda: any(e.get("event") == "stream.subscribed" for e in ws_a.events()) and any(e.get("event") == "stream.subscribed" for e in ws_b.events()))
        sub_a = next(e for e in ws_a.events() if e.get("event") == "stream.subscribed")
        sub_b = next(e for e in ws_b.events() if e.get("event") == "stream.subscribed")
        check("subscribe ack request_id/subscriptions", sub_a["data"]["request_id"] == 1 and sub_a["data"]["subscriptions"] == ["*/*"])
        check("B wildcard ack", sub_b["data"]["request_id"] == "b1" and sub_b["data"]["subscriptions"] == ["*/raw"])

        # routing: serial:COM3/raw -> both; serial:COM3/other -> A only; other/raw -> both; other/other -> A only
        explicit_ts = 1_700_000_000_000_000_000
        await asyncio.to_thread(hub.publish, "serial:COM3", "raw", b"A0", timestamp_ns=explicit_ts)
        hub.publish("serial:COM3", "other", b"O0")
        await asyncio.to_thread(hub.publish, "other", "raw", b"B0")
        hub.publish("other", "other", b"O1")
        await wait_until(lambda: len(ws_a.sent_binary) >= 4 and len(ws_b.sent_binary) >= 2)
        check("A wildcard receives all 4", len(ws_a.sent_binary) == 4)
        check("B receives only matching raw topics", len(ws_b.sent_binary) == 2)
        frames_a = [decode_stream_frame(f) for f in ws_a.sent_binary]
        frames_b = [decode_stream_frame(f) for f in ws_b.sent_binary]
        check("A frame contents", [(f["session"], f["channel"], f["payload"]) for f in frames_a] == [("serial:COM3", "raw", b"A0"), ("serial:COM3", "other", b"O0"), ("other", "raw", b"B0"), ("other", "other", b"O1")])
        check("B frame contents", [(f["session"], f["channel"], f["payload"]) for f in frames_b] == [("serial:COM3", "raw", b"A0"), ("other", "raw", b"B0")])
        check("explicit timestamp preserved", frames_a[0]["timestamp_ns"] == explicit_ts)
        check("seq independent per stream", frames_a[0]["seq"] == 1 and frames_a[1]["seq"] == 1 and frames_a[2]["seq"] == 1 and frames_a[3]["seq"] == 1)
        check("thread publish incremented existing stream seq", hub.publish("serial:COM3", "raw", b"A1") == 2)
        await wait_until(lambda: len(ws_a.sent_binary) >= 5 and len(ws_b.sent_binary) >= 3)
        check("seq 2 delivered", decode_stream_frame(ws_a.sent_binary[-1])["seq"] == 2)
        check("default timestamp near now", abs(decode_stream_frame(ws_a.sent_binary[-1])["timestamp_ns"] - time.time_ns()) < 5_000_000_000)

        # invalid topics must not change subscriptions
        ws_a.push_json({"action": "stream.subscribe", "request_id": 2, "topics": ["*"]})
        await wait_until(lambda: any(e.get("event") == "stream.error" and e["data"].get("code") == "invalid-topics" for e in ws_a.events()))
        err = next(e for e in ws_a.events() if e.get("event") == "stream.error" and e["data"].get("code") == "invalid-topics")
        check("invalid topics error", err["data"]["request_id"] == 2)
        ws_a.push_json({"action": "stream.stats", "request_id": 3})
        await wait_until(lambda: any(e.get("event") == "stream.stats" for e in ws_a.events()))
        stats_a = next(e for e in ws_a.events() if e.get("event") == "stream.stats")
        check("invalid subscribe left subscriptions intact", stats_a["data"]["subscriptions"] == ["*/*"])
        check("stats counters/limits", stats_a["data"]["request_id"] == 3 and stats_a["data"]["queued_batches"] == 0 and stats_a["data"]["queued_bytes"] == 0 and stats_a["data"]["dropped_batches"] == 0 and stats_a["data"]["dropped_bytes"] == 0 and stats_a["data"]["queue_capacity_batches"] == STREAM_QUEUE_CAPACITY_BATCHES and stats_a["data"]["queue_max_bytes"] == STREAM_QUEUE_MAX_BYTES)

        ws_a.push_json({"action": "stream.unsubscribe", "request_id": 4, "topics": ["*/*"]})
        await wait_until(lambda: any(e.get("event") == "stream.unsubscribed" for e in ws_a.events()))
        hub.publish("serial:COM3", "raw", b"A2")
        await wait_until(lambda: len(ws_b.sent_binary) >= 4)
        check("unsubscribe stops delivery", len(ws_a.sent_binary) == 5 and len(ws_b.sent_binary) == 4)
        ws_a.push_json({"action": "stream.ping"})
        await wait_until(lambda: any(e.get("event") == "stream.pong" for e in ws_a.events()))
        check("stream.ping -> stream.pong", any(e.get("event") == "stream.pong" and "timestamp" in e["data"] for e in ws_a.events()))
        ws_a.push_json({"action": "nope", "request_id": 5})
        ws_a.push_raw("{bad json")
        await wait_until(lambda: len([e for e in ws_a.events() if e.get("event") == "stream.error"]) >= 3)
        codes = [e["data"]["code"] for e in ws_a.events() if e.get("event") == "stream.error"]
        check("unknown action/invalid json errors", "invalid-action" in codes and "invalid-json" in codes)
        check("invalid json request_id null", any(e["data"]["code"] == "invalid-json" and e["data"]["request_id"] is None for e in ws_a.events() if e.get("event") == "stream.error"))
    finally:
        ws_a.disconnect()
        ws_b.disconnect()
        await asyncio.wait_for(asyncio.gather(task_a, task_b, return_exceptions=True), timeout=2)
        check("disconnect unregisters connections", hub.connection_count == 0)
        check("publish after disconnect does not raise", hub.publish("serial:COM3", "raw", b"after") >= 1)


async def test_backpressure_and_drop_counters() -> None:
    print("[3] bounded queues, drop-oldest, per-connection isolation, stats")
    max_id = 8
    max_payload = 32
    # max legal frame = 28 + 2*8 + 32 = 76 bytes; emitted frame s/c = 28 + 1 + 1 + 32 = 62 bytes
    max_frame = 76
    frame_len = 28 + 1 + 1 + max_payload
    hub = StreamHub(queue_capacity_batches=2, queue_max_bytes=2 * frame_len, max_batch_bytes=max_payload, max_id_bytes=max_id)
    hub.set_loop(asyncio.get_running_loop())
    ws_slow = FakeWebSocket(gate_open=False)
    ws_fast = FakeWebSocket(gate_open=True)
    task_slow = asyncio.create_task(hub.handle_websocket(ws_slow))
    task_fast = asyncio.create_task(hub.handle_websocket(ws_fast))
    try:
        await wait_until(lambda: len(ws_slow.sent_text) >= 1 and len(ws_fast.sent_text) >= 1)
        ws_slow.push_json({"action": "stream.subscribe", "request_id": 1, "topics": ["*/*"]})
        ws_fast.push_json({"action": "stream.subscribe", "request_id": 1, "topics": ["*/*"]})
        await wait_until(lambda: len(ws_slow.sent_text) >= 2 and len(ws_fast.sent_text) >= 2)
        payload = b"x" * max_payload  # 32 bytes, full payload makes frame=76
        # gate closed: slow writer starts sending first frame then blocks
        hub.publish("s", "c", payload)
        await asyncio.wait_for(ws_slow.send_started.wait(), timeout=1)
        for _ in range(4):
            hub.publish("s", "c", payload)
            await asyncio.sleep(0.01)
        await wait_until(lambda: len(ws_fast.sent_binary) == 5)
        check("fast connection receives all batches", len(ws_fast.sent_binary) == 5)
        slow_conn = next(c for c in hub._connections.values() if c.websocket is ws_slow)
        check("slow queue bounded by capacity during block", len(slow_conn.queue) <= 2 and slow_conn.queued_bytes <= 2 * frame_len, (len(slow_conn.queue), slow_conn.queued_bytes))
        # release slow writer; it should have 1 in-flight + 2 newest queued = 3 frames (seq 1,4,5)
        ws_slow.send_gate.set()
        await wait_until(lambda: len(ws_slow.sent_binary) == 3)
        slow_frames = [decode_stream_frame(f) for f in ws_slow.sent_binary]
        check("drop-oldest keeps newest tail", [f["seq"] for f in slow_frames] == [1, 4, 5], [f["seq"] for f in slow_frames])
        check("fast has no gaps", [decode_stream_frame(f)["seq"] for f in ws_fast.sent_binary] == [1, 2, 3, 4, 5])
        ws_slow.push_json({"action": "stream.stats", "request_id": 9})
        ws_fast.push_json({"action": "stream.stats", "request_id": 9})
        await wait_until(lambda: any(e.get("event") == "stream.stats" for e in ws_slow.events()) and any(e.get("event") == "stream.stats" for e in ws_fast.events()))
        slow_stats = next(e for e in ws_slow.events() if e.get("event") == "stream.stats")["data"]
        fast_stats = next(e for e in ws_fast.events() if e.get("event") == "stream.stats")["data"]
        check("slow dropped counters", slow_stats["dropped_batches"] == 2 and slow_stats["dropped_bytes"] == 2 * frame_len, slow_stats)
        check("slow queue drains after release", slow_stats["queued_batches"] == 0 and slow_stats["queued_bytes"] == 0)
        check("fast connection unaffected", fast_stats["dropped_batches"] == 0 and fast_stats["dropped_bytes"] == 0, fast_stats)
        ws_slow.disconnect()
        ws_fast.disconnect()
        await asyncio.wait_for(asyncio.gather(task_slow, task_fast, return_exceptions=True), timeout=2)
        check("slow/fast disconnect cleanup", hub.connection_count == 0)

        # byte-budget limit (capacity generous, bytes only allow 2 encoded frames)
        hub2 = StreamHub(queue_capacity_batches=10, queue_max_bytes=3 * frame_len, max_batch_bytes=max_payload, max_id_bytes=max_id)
        hub2.set_loop(asyncio.get_running_loop())
        ws_byte = FakeWebSocket(gate_open=False)
        task_byte = asyncio.create_task(hub2.handle_websocket(ws_byte))
        try:
            await wait_until(lambda: len(ws_byte.sent_text) >= 1)
            ws_byte.push_json({"action": "stream.subscribe", "request_id": 1, "topics": ["*/*"]})
            await wait_until(lambda: len(ws_byte.sent_text) >= 2)
            hub2.publish("s", "c", payload)
            await asyncio.wait_for(ws_byte.send_started.wait(), timeout=1)
            for _ in range(4):
                hub2.publish("s", "c", payload)
                await asyncio.sleep(0.01)
            ws_byte.send_gate.set()
            await wait_until(lambda: len(ws_byte.sent_binary) == 4)
            seqs = [decode_stream_frame(f)["seq"] for f in ws_byte.sent_binary]
            check("byte budget drops oldest and preserves newest", seqs == [1, 3, 4, 5], seqs)
            ws_byte.push_json({"action": "stream.stats", "request_id": 10})
            await wait_until(lambda: any(e.get("event") == "stream.stats" for e in ws_byte.events()))
            byte_stats = next(e for e in ws_byte.events() if e.get("event") == "stream.stats")["data"]
            check("byte limit drop counters", byte_stats["dropped_batches"] == 1 and byte_stats["dropped_bytes"] == frame_len, byte_stats)
        finally:
            ws_byte.disconnect()
            await asyncio.wait_for(task_byte, timeout=2)
    finally:
        pass


async def test_legacy_event_manager() -> None:
    print("[4] legacy /ws EventManager compatibility")
    legacy = EventManager()
    loop = asyncio.get_running_loop()
    legacy.set_loop(loop)
    ws = FakeWebSocket()
    task = asyncio.create_task(legacy.handle_websocket(ws))
    try:
        await wait_until(lambda: len(ws.sent_text) >= 2)
        events = ws.events()
        check("legacy ws.connected", any(e.get("event") == "ws.connected" for e in events))
        check("legacy connect log", any(e.get("event") == "log" for e in events))
        ws.push_json({"action": "ping"})
        await wait_until(lambda: any(e.get("event") == "pong" for e in ws.events()))
        check("legacy ping -> pong", any(e.get("event") == "pong" for e in ws.events()))
        await legacy.emit_async("legacy.test", {"value": 7})
        await wait_until(lambda: any(e.get("event") == "legacy.test" for e in ws.events()))
        check("legacy JSON broadcast", any(e.get("event") == "legacy.test" and e["data"] == {"value": 7} for e in ws.events()))
        legacy.emit_binary(b"\x01\x02\x03", data_type=0)
        await wait_until(lambda: len(ws.sent_binary) >= 1)
        check("legacy binary format unchanged", len(ws.sent_binary) >= 1 and ws.sent_binary[0][:9] == struct.pack("<BII", 0, 1, 3) and ws.sent_binary[0][9:] == b"\x01\x02\x03")
        check("legacy connection count", legacy.connection_count == 1)
        ws.disconnect()
        await asyncio.wait_for(task, timeout=2)
        check("legacy disconnect cleanup", legacy.connection_count == 0)
    finally:
        if not task.done():
            task.cancel()


async def main_async() -> None:
    await test_hub_validation_and_protocol()
    await test_backpressure_and_drop_counters()
    await test_legacy_event_manager()


def main() -> int:
    test_encode_decode()
    asyncio.run(main_async())
    print(f"\n{'FAIL' if failures else 'PASS'}: {len(failures)} failure(s)")
    if failures:
        print("failed:", ", ".join(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
