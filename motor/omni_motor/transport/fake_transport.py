"""In-memory transport driving FakeMotorDevice with simulated time."""

from __future__ import annotations

import threading
import time

from ..testing.fake_device import FakeMotorDevice
from .base import TransportError

FAKE_PORT = "FAKE"


def list_fake_ports() -> list[dict[str, str]]:
    return [
        {
            "device": FAKE_PORT,
            "description": "OMNI Motor simulator",
            "hwid": "omni-motor-fake",
        }
    ]


class FakeMotorTransport:
    """Thread-safe byte transport with a real-time driven fake device."""

    def __init__(self, device: FakeMotorDevice | None = None) -> None:
        self.device = device or FakeMotorDevice()
        self._lock = threading.Lock()
        self._rx = bytearray()
        self._opened = False
        self._last_tick = 0.0

    def open(self) -> None:
        with self._lock:
            if not self._opened:
                self._opened = True
                self._last_tick = time.monotonic()

    def close(self) -> None:
        with self._lock:
            self._opened = False
            self._rx.clear()

    def write(self, data: bytes) -> None:
        with self._lock:
            if not self._opened:
                raise TransportError("fake transport is not open")
            response = self.device.receive(data)
            if response:
                self._rx.extend(response)

    def read(self, timeout: float) -> bytes:
        sleep_s = min(max(0.0, float(timeout)), 0.005)
        if sleep_s > 0:
            time.sleep(sleep_s)
        with self._lock:
            if not self._opened:
                raise TransportError("fake transport is not open")
            now = time.monotonic()
            elapsed_ms = int((now - self._last_tick) * 1000)
            if elapsed_ms > 0:
                self._last_tick += elapsed_ms / 1000.0
                out = self.device.tick(elapsed_ms)
                if out:
                    self._rx.extend(out)
            data = bytes(self._rx)
            self._rx.clear()
            return data
