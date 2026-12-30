"""WinUSB DFU transport/manager unit tests (fake WinUSB session, no hardware)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.usb_dfu import (  # noqa: E402
    DFU_REQ_ABORT,
    DFU_REQ_CLRSTATUS,
    DFU_REQ_DETACH,
    DFU_REQ_DNLOAD,
    DFU_REQ_GETSTATE,
    DFU_REQ_GETSTATUS,
    DFU_REQ_UPLOAD,
    DFU_STATE_DFU_IDLE,
    DfuStatus,
)
from core.usb_dfu_winusb import DfuManager, WinUsbDfuTransport  # noqa: E402


def _string_desc(text: str) -> bytes:
    data = text.encode("utf-16-le")
    return bytes([len(data) + 2, 3]) + data


def _config_desc(interface: int = 0, protocol: int = 2) -> bytes:
    iface = bytes([9, 4, interface, 0, 0, 0xFE, 1, protocol, 4])
    func = bytes([9, 0x21, 0x0B]) + (255).to_bytes(2, "little") + (64).to_bytes(2, "little") + (0x011A).to_bytes(2, "little")
    total = 9 + len(iface) + len(func)
    header = bytes([9, 2, total & 0xFF, total >> 8, 1, 1, 0, 0x80, 25])
    return header + iface + func


class FakeSession:
    def __init__(self, interface: int = 0, protocol: int = 2) -> None:
        self.device = SimpleNamespace(vid=0xC251, pid=0x0018,
                                      interface_number=interface,
                                      interface_protocol=protocol)
        self.config = _config_desc(interface, protocol)
        self.strings = {4: _string_desc("@Internal Flash /0x08020000/01*128Kg")}
        self.controls: list[tuple] = []
        self.closed = False
        self.status_reply = bytes([0, 0x10, 0x20, 0x30, DFU_STATE_DFU_IDLE, 0])
        self.upload_reply = b"\xAA\x55\x01\x02"

    def control(self, request_type, request, value, index, length, data=b""):
        self.controls.append((request_type, request, value, index, length, bytes(data)))
        if request_type == 0x80 and request == 6:
            if value == 0x0200:
                return self.config[:length]
            if value >> 8 == 0x03:
                index_value = value & 0xFF
                return self.strings.get(index_value, b"")[:length]
            return b""
        if request_type == 0xA1 and request == DFU_REQ_GETSTATUS:
            return self.status_reply[:length]
        if request_type == 0xA1 and request == DFU_REQ_GETSTATE:
            return bytes([DFU_STATE_DFU_IDLE])[:length]
        if request_type == 0xA1 and request == DFU_REQ_UPLOAD:
            return self.upload_reply[:length]
        return b""

    def close(self):
        self.closed = True


class TransportTests(unittest.TestCase):
    def test_get_info_parses_descriptors(self):
        session = FakeSession()
        transport = WinUsbDfuTransport(session)
        info = transport.get_info()
        self.assertEqual((info.vid, info.pid, info.interface), (0xC251, 0x0018, 0))
        self.assertEqual(info.protocol, 2)
        self.assertEqual(info.attributes, 0x0B)
        self.assertEqual(info.transfer_size, 64)
        self.assertEqual(info.bcd_dfu_version, 0x011A)
        self.assertEqual(info.layout, "@Internal Flash /0x08020000/01*128Kg")

    def test_requests_have_dfu_class_shape(self):
        session = FakeSession(interface=0)
        transport = WinUsbDfuTransport(session)
        status = transport.get_status()
        self.assertEqual(status, DfuStatus(0, 0x302010, 2, 0))
        self.assertEqual(session.controls[-1], (0xA1, DFU_REQ_GETSTATUS, 0, 0, 6, b""))
        self.assertEqual(transport.get_state(), 2)
        self.assertEqual(session.controls[-1], (0xA1, DFU_REQ_GETSTATE, 0, 0, 1, b""))
        transport.clear_status()
        self.assertEqual(session.controls[-1], (0x21, DFU_REQ_CLRSTATUS, 0, 0, 0, b""))
        transport.abort()
        self.assertEqual(session.controls[-1], (0x21, DFU_REQ_ABORT, 0, 0, 0, b""))
        transport.detach(255)
        self.assertEqual(session.controls[-1], (0x21, DFU_REQ_DETACH, 255, 0, 0, b""))
        transport.dnload(2, b"\x01\x02")
        self.assertEqual(session.controls[-1], (0x21, DFU_REQ_DNLOAD, 2, 0, 2, b"\x01\x02"))
        transport.dnload(2, b"")
        self.assertEqual(session.controls[-1], (0x21, DFU_REQ_DNLOAD, 2, 0, 0, b""))
        self.assertEqual(transport.upload(3, 4), b"\xAA\x55\x01\x02")
        self.assertEqual(session.controls[-1], (0xA1, DFU_REQ_UPLOAD, 3, 0, 4, b""))


class FakeWinUsbManager:
    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.sessions: dict[str, FakeSession] = {}
        self.opened: list[dict] = []

    def devices(self, guids=None):
        return {"success": True, "devices": [
            {"path": r"\\?\usb#vid_c251&pid_0018#test", "vid": "0xC251",
             "pid": "0x0018", "interfaceNumber": 0},
            {"path": r"\\?\usb#vid_1234&pid_5678#other", "vid": "0x1234",
             "pid": "0x5678", "interfaceNumber": 0},
        ]}

    def open(self, session_id, *, path=None, vid=None, pid=None, interface=0,
             timeout_ms=1000, guids=None):
        self.opened.append({"path": path, "interface": interface, "timeout_ms": timeout_ms})
        self.sessions[session_id] = self.session
        return {"success": True, "device": {"path": path}}

    def get_session(self, session_id):
        return self.sessions.get(session_id)

    def close(self, session_id):
        session = self.sessions.pop(session_id, None)
        if session:
            session.close()
        return {"success": True}


class ManagerTests(unittest.TestCase):
    def test_filters_to_omni_dfu_and_opens_winusb(self):
        session = FakeSession()
        winusb = FakeWinUsbManager(session)
        manager = DfuManager(winusb)
        listing = manager.devices()
        self.assertEqual(len(listing["devices"]), 1)
        opened = manager.open("dfu", pid=0x0018)
        self.assertTrue(opened["success"], opened)
        self.assertEqual(opened["device"]["pid"], "0x0018")
        self.assertEqual(winusb.opened[-1]["path"], r"\\?\usb#vid_c251&pid_0018#test")
        status = manager.status("dfu")
        self.assertTrue(status["connected"])
        self.assertEqual(status["status"]["stateName"], "dfuIDLE")
        self.assertTrue(manager.close("dfu")["success"])
        self.assertTrue(session.closed)

    def test_missing_session_is_reported(self):
        manager = DfuManager(FakeWinUsbManager(FakeSession()))
        result = manager.download("none", 0x08020000, b"x")
        self.assertFalse(result["success"])
        self.assertEqual(result["code"], "dfu_not_open")


if __name__ == "__main__":
    unittest.main()
