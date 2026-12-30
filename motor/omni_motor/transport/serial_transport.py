"""pyserial transport for USART3/CH340 (460800 8N1 first)."""

from __future__ import annotations

import os
import uuid
from typing import Any

try:
    from common import com_lease
except ImportError:  # direct motor/tests imports put only motor/ on sys.path
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from common import com_lease

from .base import PortBusyError, PortOpenError, TransportError


def list_serial_ports() -> list[dict[str, str]]:
    """Return available serial ports in a UI-friendly shape."""

    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    result: list[dict[str, str]] = []
    for port in list_ports.comports():
        result.append(
            {
                "device": port.device,
                "description": port.description or "",
                "hwid": port.hwid or "",
            }
        )
    return sorted(result, key=lambda item: item["device"])


class SerialTransport:
    """Exclusive serial port transport backed by pyserial."""

    def __init__(self, port: str, baudrate: int = 460800) -> None:
        self._port = port
        self._baudrate = int(baudrate)
        self._serial: Any | None = None
        self._lease_owner: str | None = None

    def open(self) -> None:
        if self._serial is not None:
            return
        try:
            import serial
        except ImportError as exc:
            raise PortOpenError("pyserial is not installed") from exc
        owner = f"motor:{uuid.uuid4().hex[:12]}:{os.getpid()}"
        try:
            com_lease.acquire(self._port, owner, "motor", "motor-session")
        except com_lease.ComLeaseError as exc:
            raise PortBusyError(str(exc)) from exc
        self._lease_owner = owner
        try:
            self._serial = serial.Serial(
                port=self._port,
                baudrate=self._baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0,
                write_timeout=0.5,
            )
        except (serial.SerialException, OSError) as exc:
            self._release_lease()
            raise PortOpenError(f"open {self._port} failed: {exc}") from exc
        except Exception:
            self._release_lease()
            raise
        try:
            self._serial.reset_input_buffer()
        except (serial.SerialException, OSError):
            pass

    def _release_lease(self) -> None:
        owner = self._lease_owner
        self._lease_owner = None
        if owner:
            try:
                com_lease.release(self._port, owner)
            except Exception:
                pass

    def close(self) -> None:
        serial_obj = self._serial
        self._serial = None
        if serial_obj is not None:
            try:
                serial_obj.close()
            except Exception:
                pass
        self._release_lease()

    def write(self, data: bytes) -> None:
        serial_obj = self._serial
        if serial_obj is None:
            raise TransportError("serial port is not open")
        try:
            serial_obj.write(data)
            serial_obj.flush()
        except Exception as exc:
            raise TransportError(f"serial write failed: {exc}") from exc

    def read(self, timeout: float) -> bytes:
        serial_obj = self._serial
        if serial_obj is None:
            raise TransportError("serial port is not open")
        try:
            waiting = serial_obj.in_waiting
            if waiting:
                return bytes(serial_obj.read(min(waiting, 4096)))
            serial_obj.timeout = max(0.001, float(timeout))
            first = serial_obj.read(1)
            if not first:
                return b""
            waiting = serial_obj.in_waiting
            return bytes(first) + bytes(
                serial_obj.read(min(waiting, 4095))
            )
        except Exception as exc:
            raise TransportError(f"serial read failed: {exc}") from exc
