"""Regression test for SerialBackend.echo cursor handling (no hardware)."""

from __future__ import annotations

import os
import sys
import unittest

BUS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BUS_DIR not in sys.path:
    sys.path.insert(0, BUS_DIR)

from core.serial_backend import SerialBackend  # noqa: E402


class _Events:
    def log(self, *args, **kwargs):
        pass

    def emit(self, *args, **kwargs):
        pass


class _EchoSerial:
    is_open = True

    def __init__(self, capture):
        self.capture = capture
        self.written = bytearray()

    def write(self, data):
        self.written += bytes(data)
        self.capture.append(bytes(data))
        return len(data)


class SerialEchoTest(unittest.TestCase):
    def test_echo_starts_from_current_capture_cursor(self):
        backend = SerialBackend(_Events(), "cli")
        backend._serial = _EchoSerial(backend._capture)
        result = backend.echo(size=16, count=3, pattern="increment", timeout_ms=50)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["iterations"], 3)
        self.assertEqual(result["mismatches"], 0)
        self.assertEqual(result["bytesEachWay"], 48)
        self.assertEqual(result["next_seq"], 4)
        self.assertEqual(len(backend._serial.written), 48)


if __name__ == "__main__":
    unittest.main()
