"""USB DFU/DfuSe 协议层离线测试（mock transport，不打开设备）"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.usb_dfu import (  # noqa: E402
    DFU_CMD_ERASE,
    DFU_CMD_SET_ADDRESS_POINTER,
    DFU_STATE_DFU_DNLOAD_IDLE,
    DFU_STATE_DFU_IDLE,
    DFU_STATE_DFU_UPLOAD_IDLE,
    DFU_STATE_DFU_ERROR,
    DFU_STATUS_ERR_ERASE,
    DFU_STATUS_OK,
    DfuDevice,
    DfuDeviceInfo,
    DfuError,
    DfuStatus,
    parse_layout,
)


class MockTransport:
    def __init__(self, transfer_size: int = 8, layout: str = "@Flash /0x08000000/01*016Kg") -> None:
        self.info = DfuDeviceInfo(vid=0xC251, pid=0x0018, transfer_size=transfer_size,
                                  protocol=2, attributes=0x0B, layout=layout)
        self.calls: list[tuple] = []
        self.state = DFU_STATE_DFU_IDLE
        self.status = DFU_STATUS_OK
        self.uploads: dict[int, bytes] = {}
        self.closed = False

    def get_info(self):
        return self.info

    def get_status(self):
        self.calls.append(("get_status",))
        return DfuStatus(self.status, 0, self.state, 0)

    def get_state(self):
        self.calls.append(("get_state",))
        return self.state

    def clear_status(self):
        self.calls.append(("clear_status",))
        self.status = DFU_STATUS_OK
        self.state = DFU_STATE_DFU_IDLE

    def abort(self):
        self.calls.append(("abort",))
        self.state = DFU_STATE_DFU_IDLE

    def detach(self, timeout_ms):
        self.calls.append(("detach", timeout_ms))

    def dnload(self, block, data):
        self.calls.append(("dnload", block, bytes(data)))
        if block == 0 and data and data[0] == DFU_CMD_ERASE:
            if self.status != DFU_STATUS_OK:
                self.state = DFU_STATE_DFU_ERROR
                return
            self.state = DFU_STATE_DFU_IDLE
            return
        if block == 0 and data and data[0] == DFU_CMD_SET_ADDRESS_POINTER:
            self.state = DFU_STATE_DFU_IDLE
            return
        if len(data) == 0:
            self.state = DFU_STATE_DFU_IDLE
            return
        if self.status != DFU_STATUS_OK:
            self.state = DFU_STATE_DFU_ERROR
            return
        self.state = DFU_STATE_DFU_DNLOAD_IDLE

    def upload(self, block, length):
        self.calls.append(("upload", block, length))
        self.state = DFU_STATE_DFU_UPLOAD_IDLE
        return self.uploads.get(block, b"")[:length]

    def close(self):
        self.closed = True


class LayoutTests(unittest.TestCase):
    def test_parse_layout(self):
        text = "@Internal Flash   /0x08020000/01*128Kg"
        self.assertEqual(parse_layout(text), [(0x08020000, 128 * 1024)])

    def test_parse_layout_multi(self):
        text = "@Internal Flash /0x08000000/03*016Ka,01*016Kg,01*064Kg,07*128Kg"
        segments = parse_layout(text)
        self.assertEqual(len(segments), 12)
        self.assertEqual(segments[0], (0x08000000, 16 * 1024))
        self.assertEqual(segments[3], (0x0800C000, 16 * 1024))
        self.assertEqual(segments[4], (0x08010000, 64 * 1024))
        self.assertEqual(segments[5], (0x08020000, 128 * 1024))

    def test_invalid_layout(self):
        self.assertEqual(parse_layout(""), [])
        self.assertEqual(parse_layout("@x"), [])


class DownloadTests(unittest.TestCase):
    def test_download_sequence(self):
        transport = MockTransport(transfer_size=8)
        device = DfuDevice(transport, sleep=lambda _s: None)
        data = bytes(range(20))
        device.download(0x08000000, data)
        dnloads = [c for c in transport.calls if c[0] == "dnload"]
        self.assertEqual(dnloads[0][2][0], DFU_CMD_SET_ADDRESS_POINTER)
        self.assertEqual(dnloads[1][2][0], DFU_CMD_ERASE)
        self.assertEqual(dnloads[2][1], 2)
        self.assertEqual(dnloads[2][2], data[:8])
        self.assertEqual(dnloads[3][1], 3)
        self.assertEqual(dnloads[3][2], data[8:16])
        self.assertEqual(dnloads[4][1], 4)
        self.assertEqual(dnloads[4][2], data[16:20])

    def test_download_no_erase(self):
        transport = MockTransport(transfer_size=8)
        device = DfuDevice(transport, sleep=lambda _s: None)
        device.download(0x08000000, b"12345678", erase=False)
        dnloads = [c for c in transport.calls if c[0] == "dnload"]
        self.assertEqual(dnloads[0][2][0], DFU_CMD_SET_ADDRESS_POINTER)
        self.assertEqual(dnloads[1][1], 2)

    def test_download_erase_error(self):
        transport = MockTransport()
        transport.status = DFU_STATUS_ERR_ERASE
        device = DfuDevice(transport, sleep=lambda _s: None)
        with self.assertRaises(DfuError) as ctx:
            device.download(0x08000000, b"1234")
        self.assertEqual(ctx.exception.status, DFU_STATUS_ERR_ERASE)

    def test_download_timeout(self):
        transport = MockTransport()
        transport.state = DFU_STATE_DFU_IDLE
        device = DfuDevice(transport, timeout=0.01, sleep=lambda _s: None)
        with self.assertRaises(DfuError) as ctx:
            device.wait_for((DFU_STATE_DFU_UPLOAD_IDLE,))
        self.assertEqual(ctx.exception.code, "dfu_timeout")


class UploadTests(unittest.TestCase):
    def test_upload_sequence(self):
        transport = MockTransport(transfer_size=8)
        transport.uploads = {2: b"abcdefgh", 3: b"ijkl"}
        device = DfuDevice(transport, sleep=lambda _s: None)
        data = device.upload(0x08000000, 12)
        self.assertEqual(data, b"abcdefghijkl")
        uploads = [c for c in transport.calls if c[0] == "upload"]
        self.assertEqual(uploads, [("upload", 2, 8), ("upload", 3, 4)])

    def test_leave(self):
        transport = MockTransport()
        device = DfuDevice(transport, sleep=lambda _s: None)
        device.leave()
        dnloads = [c for c in transport.calls if c[0] == "dnload"]
        self.assertEqual(dnloads[-1], ("dnload", 0, b""))

    def test_close(self):
        transport = MockTransport()
        DfuDevice(transport).close()
        self.assertTrue(transport.closed)


if __name__ == "__main__":
    unittest.main()
