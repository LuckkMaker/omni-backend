"""SerialTransport unit tests with a pyserial stub (no physical COM port)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from common import com_lease  # noqa: E402
from omni_motor.transport import (
    PortBusyError,
    PortOpenError,
    SerialTransport,
    TransportError,
    list_serial_ports,
)


class _StubSerial:
    def __init__(self, rx: bytes = b"") -> None:
        self.rx = bytearray(rx)
        self.written = bytearray()
        self.timeout = 0.0
        self.closed = False
        self.reset_called = False
        self.fail_write = False

    @property
    def in_waiting(self) -> int:
        return len(self.rx)

    def read(self, size: int = 1) -> bytes:
        if self.timeout > 0 and not self.rx:
            return b""
        count = min(size, len(self.rx))
        data = bytes(self.rx[:count])
        del self.rx[:count]
        return data

    def write(self, data: bytes) -> None:
        if self.fail_write:
            raise OSError("write failed")
        self.written.extend(data)

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        self.reset_called = True
        self.rx.clear()

    def close(self) -> None:
        self.closed = True


def test_serial_transport_roundtrip_with_stub(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import serial

    monkeypatch.setenv("OMNI_COM_LEASE_DIR", str(tmp_path))
    created: list[_StubSerial] = []

    def fake_serial(**kwargs: object) -> _StubSerial:
        stub = _StubSerial(b"stale")
        created.append(stub)
        assert kwargs["port"] == "COM9"
        assert kwargs["baudrate"] == 460800
        assert kwargs["timeout"] == 0
        return stub

    monkeypatch.setattr(serial, "Serial", fake_serial)
    transport = SerialTransport("COM9", 460800)
    transport.open()
    stub = created[0]
    assert stub.reset_called is True

    transport.write(b"abc")
    assert bytes(stub.written) == b"abc"
    stub.rx.extend(b"response")
    assert transport.read(0.01) == b"response"
    assert transport.read(0.01) == b""

    stub.fail_write = True
    with pytest.raises(TransportError):
        transport.write(b"x")
    transport.close()
    assert stub.closed is True
    with pytest.raises(TransportError):
        transport.read(0.01)
    assert com_lease.status("COM9") is None


def test_serial_open_failure_and_port_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import serial
    from serial.tools import list_ports

    monkeypatch.setenv("OMNI_COM_LEASE_DIR", str(tmp_path))

    def failing_serial(**_kwargs: object) -> None:
        raise serial.SerialException("access denied")

    monkeypatch.setattr(serial, "Serial", failing_serial)
    transport = SerialTransport("COM404", 460800)
    with pytest.raises(PortOpenError):
        transport.open()
    assert com_lease.status("COM404") is None

    class _Port:
        def __init__(self, device: str, description: str) -> None:
            self.device = device
            self.description = description
            self.hwid = "USB VID:PID=1A86:7523"

    monkeypatch.setattr(
        list_ports,
        "comports",
        lambda: [_Port("COM9", "USB-SERIAL CH340"), _Port("COM5", "CH340")],
    )
    ports = list_serial_ports()
    assert [item["device"] for item in ports] == ["COM5", "COM9"]
    assert ports[0]["description"] == "CH340"


def test_serial_transport_lease_busy_and_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import serial

    monkeypatch.setenv("OMNI_COM_LEASE_DIR", str(tmp_path))
    monkeypatch.setattr(serial, "Serial", lambda **_kwargs: _StubSerial())

    com_lease.acquire("COM9", "bus:cli:1", "bus", "serial")
    transport = SerialTransport("COM9", 460800)
    with pytest.raises(PortBusyError) as busy:
        transport.open()
    message = str(busy.value)
    assert "COM9" in message and "bus" in message

    assert com_lease.release("COM9", "bus:cli:1") is True
    transport.open()
    owner = com_lease.status("COM9")
    assert owner is not None
    assert owner["service"] == "motor"
    assert owner["operation"] == "motor-session"
    assert owner["port"] == "COM9"

    transport.close()
    assert com_lease.status("COM9") is None
