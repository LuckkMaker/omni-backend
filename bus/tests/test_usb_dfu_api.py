"""USB DFU API layer tests with a fake manager (no WinUSB hardware)."""

from __future__ import annotations

import asyncio
import base64
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api import usb_dfu  # noqa: E402


class FakeManager:
    def __init__(self):
        self.calls = []

    def devices(self):
        return {"success": True, "devices": [{"vid": "0xC251", "pid": "0x0018"}]}

    def open(self, session_id, **kwargs):
        self.calls.append(("open", session_id, kwargs))
        return {"success": True, "id": session_id, "device": {"vid": "0xC251", "pid": "0x0018"}}

    def close(self, session_id):
        return {"success": True, "id": session_id}

    def status(self, session_id):
        return {"success": True, "connected": True, "id": session_id}

    def detach(self, session_id, timeout_ms=0):
        self.calls.append(("detach", session_id, timeout_ms))
        return {"success": True, "id": session_id, "detached": True}

    def download(self, session_id, address, data, erase=True):
        self.calls.append(("download", session_id, address, data, erase))
        return {"success": True, "id": session_id, "bytes": len(data)}

    def upload(self, session_id, address, length):
        self.calls.append(("upload", session_id, address, length))
        return {"success": True, "id": session_id, "data": b"\x00\xFF"}

    def leave(self, session_id):
        self.calls.append(("leave", session_id))
        return {"success": True, "id": session_id}


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeManager()
        self.old = usb_dfu.dfu_manager
        usb_dfu.dfu_manager = self.fake

    def tearDown(self):
        usb_dfu.dfu_manager = self.old

    def test_routes_forward_requests(self):
        result = asyncio.run(usb_dfu.dfu_open(usb_dfu.OpenRequest(id="dfu", pid=0x0018)))
        self.assertTrue(result["success"])
        self.assertEqual(self.fake.calls[-1][2]["pid"], 0x0018)
        asyncio.run(usb_dfu.dfu_detach(usb_dfu.DetachRequest(id="dfu", timeout_ms=255)))
        self.assertEqual(self.fake.calls[-1], ("detach", "dfu", 255))
        asyncio.run(usb_dfu.dfu_close(usb_dfu.SessionRequest(id="dfu")))
        self.assertEqual(asyncio.run(usb_dfu.dfu_devices())["devices"][0]["pid"], "0x0018")

    def test_download_decodes_base64(self):
        payload = bytes(range(16))
        req = usb_dfu.DownloadRequest(id="dfu", address=0x08020000,
                                      dataB64=base64.b64encode(payload).decode("ascii"))
        result = asyncio.run(usb_dfu.dfu_download(req))
        self.assertTrue(result["success"])
        self.assertEqual(result["bytes"], 16)
        self.assertEqual(self.fake.calls[-1], ("download", "dfu", 0x08020000, payload, True))
        bad = usb_dfu.DownloadRequest(id="dfu", address=0x08020000, dataB64="!!!")
        self.assertEqual(asyncio.run(usb_dfu.dfu_download(bad))["code"], "dfu_invalid")

    def test_upload_encodes_base64(self):
        req = usb_dfu.UploadRequest(id="dfu", address=0x08020000, length=2)
        result = asyncio.run(usb_dfu.dfu_upload(req))
        self.assertTrue(result["success"])
        self.assertEqual(base64.b64decode(result["dataB64"]), b"\x00\xFF")
        self.assertNotIn("data", result)


if __name__ == "__main__":
    unittest.main()
