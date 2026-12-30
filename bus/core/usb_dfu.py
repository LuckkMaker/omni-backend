"""USB DFU 1.1 + ST DfuSe 1.1a host protocol (transport agnostic).

The protocol layer is shared by the omni DFU Windows driver transport and by
unit tests with a mock transport. It performs only single control transfers
through ``DfuTransport`` and implements the state polling, DfuSe block
numbering and address/layout handling in Python.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Protocol

# DFU 1.1 requests
DFU_REQ_DETACH = 0x00
DFU_REQ_DNLOAD = 0x01
DFU_REQ_UPLOAD = 0x02
DFU_REQ_GETSTATUS = 0x03
DFU_REQ_CLRSTATUS = 0x04
DFU_REQ_GETSTATE = 0x05
DFU_REQ_ABORT = 0x06

# DFU 1.1 states
DFU_STATE_APP_IDLE = 0
DFU_STATE_APP_DETACH = 1
DFU_STATE_DFU_IDLE = 2
DFU_STATE_DFU_DNLOAD_SYNC = 3
DFU_STATE_DFU_DNLOAD_BUSY = 4
DFU_STATE_DFU_DNLOAD_IDLE = 5
DFU_STATE_DFU_MANIFEST_SYNC = 6
DFU_STATE_DFU_MANIFEST = 7
DFU_STATE_DFU_MANIFEST_WAIT_RESET = 8
DFU_STATE_DFU_UPLOAD_IDLE = 9
DFU_STATE_DFU_ERROR = 10

# DFU 1.1 status
DFU_STATUS_OK = 0
DFU_STATUS_ERR_TARGET = 1
DFU_STATUS_ERR_FILE = 2
DFU_STATUS_ERR_WRITE = 3
DFU_STATUS_ERR_ERASE = 4
DFU_STATUS_ERR_CHECK_ERASED = 5
DFU_STATUS_ERR_PROG = 6
DFU_STATUS_ERR_VERIFY = 7
DFU_STATUS_ERR_ADDRESS = 8
DFU_STATUS_ERR_NOTDONE = 9
DFU_STATUS_ERR_FIRMWARE = 10
DFU_STATUS_ERR_VENDOR = 11
DFU_STATUS_ERR_USBR = 12
DFU_STATUS_ERR_POR = 13
DFU_STATUS_ERR_UNKNOWN = 14
DFU_STATUS_ERR_STALLEDPKT = 15

STATUS_NAMES = {
    0: "OK",
    1: "errTARGET",
    2: "errFILE",
    3: "errWRITE",
    4: "errERASE",
    5: "errCHECK_ERASED",
    6: "errPROG",
    7: "errVERIFY",
    8: "errADDRESS",
    9: "errNOTDONE",
    10: "errFIRMWARE",
    11: "errVENDOR",
    12: "errUSBR",
    13: "errPOR",
    14: "errUNKNOWN",
    15: "errSTALLEDPKT",
}

STATE_NAMES = {
    0: "appIDLE",
    1: "appDETACH",
    2: "dfuIDLE",
    3: "dfuDNLOAD-SYNC",
    4: "dfuDNBUSY",
    5: "dfuDNLOAD-IDLE",
    6: "dfuMANIFEST-SYNC",
    7: "dfuMANIFEST",
    8: "dfuMANIFEST-WAIT-RESET",
    9: "dfuUPLOAD-IDLE",
    10: "dfuERROR",
}

# ST DfuSe commands carried in DNLOAD/UPLOAD block 0
DFU_CMD_GET_COMMANDS = 0x00
DFU_CMD_SET_ADDRESS_POINTER = 0x21
DFU_CMD_ERASE = 0x41
DFU_CMD_READ_UNPROTECT = 0x92

DFU_ATTR_CAN_DNLOAD = 1 << 0
DFU_ATTR_CAN_UPLOAD = 1 << 1
DFU_ATTR_MANIFESTATION_TOLERANT = 1 << 2
DFU_ATTR_WILL_DETACH = 1 << 3


class DfuError(Exception):
    """DFU protocol or transport error with a stable machine-readable code."""

    def __init__(self, code: str, message: str, *, status: int | None = None,
                 state: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.state = state

    def __str__(self) -> str:
        return self.message


@dataclass
class DfuStatus:
    status: int
    poll_timeout: int
    state: int
    i_string: int

    @property
    def ok(self) -> bool:
        return self.status == DFU_STATUS_OK

    @property
    def busy(self) -> bool:
        return self.state in (
            DFU_STATE_DFU_DNLOAD_BUSY,
            DFU_STATE_DFU_MANIFEST,
            DFU_STATE_DFU_MANIFEST_SYNC,
        )

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "statusName": STATUS_NAMES.get(self.status, f"0x{self.status:02X}"),
            "pollTimeout": self.poll_timeout,
            "state": self.state,
            "stateName": STATE_NAMES.get(self.state, f"0x{self.state:02X}"),
            "iString": self.i_string,
        }


@dataclass
class DfuDeviceInfo:
    vid: int = 0
    pid: int = 0
    interface: int = 0
    protocol: int = 0
    attributes: int = 0
    transfer_size: int = 1024
    bcd_dfu_version: int = 0
    layout: str = ""

    def to_dict(self) -> dict:
        return {
            "vid": f"0x{self.vid:04X}",
            "pid": f"0x{self.pid:04X}",
            "interface": self.interface,
            "protocol": self.protocol,
            "attributes": self.attributes,
            "transferSize": self.transfer_size,
            "bcdDfuVersion": f"0x{self.bcd_dfu_version:04X}",
            "layout": self.layout,
        }


class DfuTransport(Protocol):
    """Single DFU class request transport implemented by the Windows driver."""

    def get_info(self) -> DfuDeviceInfo:
        ...

    def get_status(self) -> DfuStatus:
        ...

    def get_state(self) -> int:
        ...

    def clear_status(self) -> None:
        ...

    def abort(self) -> None:
        ...

    def detach(self, timeout_ms: int) -> None:
        ...

    def dnload(self, block: int, data: bytes) -> None:
        ...

    def upload(self, block: int, length: int) -> bytes:
        ...

    def close(self) -> None:
        ...


def parse_layout(text: str) -> list[tuple[int, int]]:
    """Parse an ST DfuSe interface string into (start, size) memory segments.

    Example: ``@Internal Flash /0x08000000/03*016Ka,01*064Kg``. The returned
    list contains one entry per sector, ordered as in the string.
    """
    if not text or "/" not in text:
        return []
    parts = text.split("/")
    if len(parts) < 3:
        return []
    try:
        base = int(parts[1].strip(), 0)
    except ValueError:
        return []
    segments: list[tuple[int, int]] = []
    address = base
    for item in ",".join(parts[2:]).split(","):
        item = item.strip()
        if not item:
            continue
        if "*" not in item:
            return segments
        count_text, rest = item.split("*", 1)
        try:
            count = int(count_text, 10)
        except ValueError:
            return segments
        digits = ""
        while rest and rest[0].isdigit():
            digits += rest[0]
            rest = rest[1:]
        if not digits:
            return segments
        value = int(digits, 10)
        unit = rest[:1]
        if unit == "K":
            size = value * 1024
        elif unit == "M":
            size = value * 1024 * 1024
        elif unit == "B":
            size = value
        else:
            return segments
        for _ in range(count):
            segments.append((address, size))
            address += size
    return segments


class DfuDevice:
    """DFU protocol engine over a transport."""

    def __init__(self, transport: DfuTransport, *, timeout: float = 10.0,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.transport = transport
        self.timeout = timeout
        self._sleep = sleep
        self._info: DfuDeviceInfo | None = None

    def info(self) -> DfuDeviceInfo:
        if self._info is None:
            self._info = self.transport.get_info()
        return self._info

    def status(self) -> DfuStatus:
        return self.transport.get_status()

    def state(self) -> int:
        return self.transport.get_state()

    def clear_status(self) -> None:
        self.transport.clear_status()

    def abort(self) -> None:
        self.transport.abort()

    def detach(self, timeout_ms: int = 0) -> None:
        self.transport.detach(timeout_ms)

    def close(self) -> None:
        self.transport.close()

    def _raise_for_status(self, status: DfuStatus) -> None:
        if status.status != DFU_STATUS_OK:
            raise DfuError(
                "dfu_status_error",
                f"DFU status {STATUS_NAMES.get(status.status, status.status)} "
                f"(state {STATE_NAMES.get(status.state, status.state)})",
                status=status.status,
                state=status.state,
            )

    def wait_for(self, states: tuple[int, ...], *, timeout: float | None = None) -> DfuStatus:
        """Poll GETSTATUS until the state is in ``states`` or an error appears."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        last = DfuStatus(DFU_STATUS_OK, 0, DFU_STATE_DFU_IDLE, 0)
        while True:
            status = self.status()
            last = status
            if status.state == DFU_STATE_DFU_ERROR:
                self._raise_for_status(status)
                raise DfuError("dfu_error", "device entered dfuERROR",
                               status=status.status, state=status.state)
            if status.state in states:
                self._raise_for_status(status)
                return status
            if time.monotonic() >= deadline:
                raise DfuError(
                    "dfu_timeout",
                    f"DFU timeout waiting for states {states}, last state "
                    f"{STATE_NAMES.get(status.state, status.state)}",
                    status=status.status,
                    state=status.state,
                )
            delay = max(status.poll_timeout, 1) / 1000.0
            self._sleep(min(delay, 0.05))

    def wait_idle(self, *, timeout: float | None = None) -> DfuStatus:
        return self.wait_for(
            (DFU_STATE_DFU_IDLE, DFU_STATE_DFU_DNLOAD_IDLE, DFU_STATE_DFU_UPLOAD_IDLE),
            timeout=timeout,
        )

    def set_address(self, address: int) -> None:
        if not (0 <= address <= 0xFFFFFFFF):
            raise DfuError("invalid_address", "DFU address must fit in 32 bits")
        self.transport.dnload(0, bytes([DFU_CMD_SET_ADDRESS_POINTER]) + address.to_bytes(4, "little"))
        self.wait_idle()

    def erase(self, address: int) -> None:
        self.transport.dnload(0, bytes([DFU_CMD_ERASE]) + (address & 0xFFFFFFFF).to_bytes(4, "little"))
        self.wait_idle()

    def _segments_for(self, address: int, length: int) -> list[tuple[int, int]]:
        segments = parse_layout(self.info().layout)
        if not segments:
            return [(address, length)]
        end = address + length
        return [(start, size) for start, size in segments if start < end and (start + size) > address]

    def download(self, address: int, data: bytes, *, erase: bool = True,
                 progress: Callable[[int, int], None] | None = None) -> None:
        info = self.info()
        chunk_size = max(1, int(info.transfer_size))
        self.set_address(address)
        if erase:
            for start, _size in self._segments_for(address, len(data)):
                self.erase(start)
        block = 2
        sent = 0
        while sent < len(data):
            chunk = data[sent:sent + chunk_size]
            self.transport.dnload(block, chunk)
            self.wait_for((DFU_STATE_DFU_DNLOAD_IDLE, DFU_STATE_DFU_IDLE))
            sent += len(chunk)
            block += 1
            if progress is not None:
                progress(sent, len(data))

    def upload(self, address: int, length: int, *,
               progress: Callable[[int, int], None] | None = None) -> bytes:
        info = self.info()
        chunk_size = max(1, int(info.transfer_size))
        self.set_address(address)
        out = bytearray()
        block = 2
        while len(out) < length:
            want = min(chunk_size, length - len(out))
            chunk = self.transport.upload(block, want)
            if not chunk:
                break
            out.extend(chunk)
            block += 1
            if progress is not None:
                progress(len(out), length)
            if len(chunk) < want:
                break
        return bytes(out)

    def leave(self) -> DfuStatus:
        """Send zero-length DNLOAD (manifest) and return the resulting status."""
        self.transport.dnload(0, b"")
        status = self.status()
        return status
