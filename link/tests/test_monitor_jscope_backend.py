import base64
import os
import struct
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.monitor_backend as mb_mod  # noqa: E402
from core.monitor_backend import MonitorBackend, MonitoredVariable  # noqa: E402
from core.monitor_jscope import (  # noqa: E402
    JSCOPE_RTT_PLUS_CONFIG_CHANNEL,
    JSCOPE_RTT_PLUS_DATA_CHANNEL,
)


class FakeRtt:
    def __init__(self):
        self.seq = 0
        self.chunks = []
        self.sent = []

    def _append(self, channel, data):
        self.seq += 1
        self.chunks.append({"seq": self.seq, "channel": channel, "data": data})

    def read_capture(self, uid, since=0, max_bytes=65536, channel=None):
        selected = [c for c in self.chunks
                    if c["seq"] >= since and (channel is None or c["channel"] == channel)]
        cursor = (selected[-1]["seq"] + 1) if selected else max(int(since), 0)
        return {
            "success": True,
            "running": True,
            "chunks": [
                {"seq": c["seq"], "channel": c["channel"],
                 "data": base64.b64encode(c["data"]).decode("ascii")}
                for c in selected
            ],
            "cursor": cursor,
            "lost": False,
            "session_reset": False,
            "dropped_bytes": 0,
        }

    def send(self, uid, data, channel=None):
        self.sent.append((channel, bytes(data)))
        if channel == 2:
            # 256-byte zero reply plus one new sample to exercise tail handling.
            sample = struct.pack("<Ih", 1000, -5000)
            self._append(1, b"\0" * 256 + sample)
        return {"success": True, "bytes_written": len(data)}


class JScopeBackendTest(unittest.TestCase):
    def setUp(self):
        self.uid = "probe-jscope"
        self.session = types.SimpleNamespace(
            target=types.SimpleNamespace(resume=lambda: None))
        self._old_backend = mb_mod.backend
        mb_mod.backend = types.SimpleNamespace(
            _get_session=lambda uid: self.session,
            is_connected=lambda uid: True,
        )

    def tearDown(self):
        mb_mod.backend = self._old_backend

    def test_rtt_plus_handshake_uses_jscope_raw_table_and_256_reply(self):
        fake = FakeRtt()
        mb = MonitorBackend()
        variables = [
            MonitoredVariable(id="v0", name="counter", address=0x20000004,
                              type="uint32", size=4),
            MonitoredVariable(id="v1", name="wave", address=0x20000008,
                              type="int16", size=2),
        ]
        mod = types.ModuleType("core.rtt_backend")
        mod.rtt_backend = fake
        with mock.patch.dict(sys.modules, {"core.rtt_backend": mod}):
            info = mb._jscope_rtt_plus_handshake(
                self.uid, variables, up_idx=1, down_idx=2)
        self.assertEqual(info["protocol"], "jscope")
        self.assertEqual(info["data_channel"], JSCOPE_RTT_PLUS_DATA_CHANNEL)
        self.assertEqual(info["config_channel"], JSCOPE_RTT_PLUS_CONFIG_CHANNEL)
        channel, sent = fake.sent[-1]
        self.assertEqual(channel, 2)
        # two symbols + zero terminator, 16 bytes each
        self.assertEqual(len(sent), 3 * 16)
        self.assertEqual(struct.unpack_from("<QII", sent, 0),
                         (0x20000004, 4, 0))
        self.assertEqual(sent[-16:], b"\0" * 16)
        # bytes after the 256-byte reply are preserved for the sample thread
        self.assertEqual(info["pending_bytes"], struct.pack("<Ih", 1000, -5000))


if __name__ == "__main__":
    unittest.main(verbosity=2)
