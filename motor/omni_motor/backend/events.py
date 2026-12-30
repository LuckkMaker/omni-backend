"""Thread-safe event hub broadcasting protocol/service events to WebSockets."""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from typing import Any


class EventHub:
    """Collects events from link threads and broadcasts JSON to WS subscribers.

    Telemetry frames arriving inside a short window are combined into one
    ``telemetry_batch`` event to reduce WebSocket/React churn.
    """

    def __init__(self, *, batch_window_s: float = 0.04) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._running = False
        self._batch_window_s = batch_window_s
        self._lock = threading.Lock()

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            if self._running:
                return
            self._loop = loop
            self._running = True
            self._thread = threading.Thread(
                target=self._dispatch_loop,
                name="omni-motor-events",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return
            self._running = False
            thread = self._thread
            self._thread = None
        self._queue.put(None)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def publish(self, event: dict[str, Any]) -> None:
        if self._running:
            self._queue.put(event)

    async def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        new_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=512)
        with self._lock:
            self._subscribers.add(new_queue)
        return new_queue

    async def unsubscribe(self, subscriber: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def _dispatch_loop(self) -> None:
        telemetry: list[dict[str, Any]] = []
        others: list[dict[str, Any]] = []
        last_flush = time.monotonic()
        while True:
            event: dict[str, Any] | None = None
            with self._lock:
                running = self._running
            try:
                event = self._queue.get(timeout=0.01)
            except queue.Empty:
                event = None
            if event is None and not running:
                break
            now = time.monotonic()
            if event is not None:
                if event.get("type") == "telemetry":
                    telemetry.append(event["frame"])
                else:
                    others.append(event)
            if others or (
                telemetry and now - last_flush >= self._batch_window_s
            ):
                for item in others:
                    self._broadcast(item)
                others.clear()
                if telemetry:
                    self._broadcast(
                        {"type": "telemetry_batch", "frames": list(telemetry)}
                    )
                    telemetry.clear()
                last_flush = now
        # Best-effort final flush on shutdown.
        for item in others:
            self._broadcast(item)
        if telemetry:
            self._broadcast(
                {"type": "telemetry_batch", "frames": list(telemetry)}
            )

    def _broadcast(self, event: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._enqueue_all, event)
        except RuntimeError:
            pass

    def _enqueue_all(self, event: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers)
        for subscriber in subscribers:
            try:
                subscriber.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    subscriber.get_nowait()
                    subscriber.put_nowait(event)
                except asyncio.QueueEmpty:
                    pass
