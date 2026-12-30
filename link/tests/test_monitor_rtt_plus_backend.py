"""MonitorBackend RTT+ handshake / sample path tests with a fake RTT backend."""

import base64
import os
import shutil
import struct
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core.monitor_backend as mb_mod  # noqa: E402
from core.monitor_backend import MonitorBackend, MonitoredVariable  # noqa: E402
from core.monitor_rtt_plus import (  # noqa: E402
    CONFIG_CHANNEL_NAME,
    DATA_CHANNEL_NAME,
    TYPE_CONFIG_ACK,
    TYPE_SAMPLE,
    encode_config_ack,
    encode_sample,
)


class FakeRttBackend:
    def __init__(self, up_channels=None, down_channels=None, samples=b""):
        self.running = False
        self.up_channels = up_channels if up_channels is not None else [
            {"index": 0, "name": "Terminal", "size": 64},
            {"index": 1, "name": DATA_CHANNEL_NAME, "size": 2048},
        ]
        self.down_channels = down_channels if down_channels is not None else [
            {"index": 0, "name": "Terminal", "size": 64},
            {"index": 1, "name": CONFIG_CHANNEL_NAME, "size": 128},
        ]
        self.samples = samples
        self.chunks = []
        self.seq = 0
        self.sent = []
        self.stop_calls = 0

    def is_running(self, uid):
        return self.running

    def start(self, uid):
        self.running = True
        return {
            "success": True,
            "up_channels": self.up_channels,
            "down_channels": self.down_channels,
        }

    def stop(self, uid, reason="user"):
        self.stop_calls += 1
        self.running = False
        return {"success": True}

    def get_capture_stats(self, uid):
        return {"available": True, "next_seq": self.seq}

    def get_channels(self, uid):
        return {"success": True, "up_channels": self.up_channels,
                "down_channels": self.down_channels}

    def _append(self, channel, data):
        self.seq += 1
        self.chunks.append({"seq": self.seq, "channel": channel, "data": data})

    def send(self, uid, data, channel=None):
        self.sent.append((channel, bytes(data)))
        if channel == 1 and bytes(data)[:2] == b"OM":
            self._append(1, encode_config_ack(seq=1, status=0))
            if self.samples:
                self._append(1, self.samples)
        return {"success": True, "bytes_written": len(data)}

    def read_capture(self, uid, since=0, max_bytes=65536, channel=None):
        selected = [c for c in self.chunks
                    if c["seq"] >= since and (channel is None or c["channel"] == channel)]
        cursor = (selected[-1]["seq"] + 1) if selected else max(int(since), 0)
        return {
            "success": True,
            "running": self.running,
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


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class RttPlusBackendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="omni_rtt_plus_test_")
        self._old_dir = mb_mod.SESSION_DIR
        mb_mod.SESSION_DIR = self.tmp
        self.uid = "probe-rtt-plus"
        self.session = types.SimpleNamespace(
            target=types.SimpleNamespace(resume=lambda: None))
        self._old_backend = mb_mod.backend
        mb_mod.backend = types.SimpleNamespace(
            _get_session=lambda uid: self.session,
            is_connected=lambda uid: True,
        )

    def tearDown(self):
        mb_mod.SESSION_DIR = self._old_dir
        mb_mod.backend = self._old_backend
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_monitor(self, fake):
        mb = MonitorBackend()
        mb._variables[self.uid] = [
            MonitoredVariable(id="v0", name="counter", address=0x20000000,
                              type="uint32", size=4),
            MonitoredVariable(id="v1", name="wave", address=0x20000010,
                              type="int16", size=2),
        ]
        mod = types.ModuleType("core.rtt_backend")
        mod.rtt_backend = fake
        return mb, mod

    def test_unknown_transport_is_rejected(self):
        mb = MonitorBackend()
        result = mb.start(self.uid, transport="auto")
        self.assertFalse(result["success"])
        self.assertIn("不支持", result["error"])

    def test_missing_rtt_plus_channels_fail_without_fallback(self):
        fake = FakeRttBackend(
            up_channels=[{"index": 0, "name": "Terminal", "size": 64}],
            down_channels=[{"index": 0, "name": "Terminal", "size": 64}])
        mb, mod = self._make_monitor(fake)
        with mock.patch.dict(sys.modules, {"core.rtt_backend": mod}):
            result = mb.start(self.uid, transport="rtt_plus")
        self.assertFalse(result["success"])
        self.assertIn("缺少 RTT+ 通道", result["error"])
        self.assertEqual(fake.stop_calls, 1)
        self.assertFalse(mb.is_running(self.uid))

    def test_rtt_plus_handshake_sample_record_status_and_export(self):
        samples = b"".join([
            encode_sample(0, 1000000, struct.pack("<Ih", 42, -7)),
            encode_sample(1, 1002000, struct.pack("<Ih", 43, -8)),
        ])
        fake = FakeRttBackend(samples=samples)
        mb, mod = self._make_monitor(fake)
        with mock.patch.dict(sys.modules, {"core.rtt_backend": mod}):
            try:
                result = mb.start(self.uid, transport="rtt_plus", rate_hz=100)
                self.assertTrue(result["success"], result)
                self.assertEqual(result["transport"], "rtt_plus")
                self.assertEqual(result["rtt_plus"]["data_channel"],
                                 DATA_CHANNEL_NAME)
                self.assertTrue(_wait_for(
                    lambda: len(mb._ring_buffers[self.uid]) >= 2))
                self.assertEqual(fake.sent[0][0], 1)
                self.assertEqual(fake.sent[0][1][:2], b"OM")

                status = mb.get_status(self.uid)
                self.assertEqual(status["transport"], "rtt_plus")
                self.assertTrue(status["rtt_plus"]["configured"])
                self.assertEqual(status["rtt_plus"]["data_channel"],
                                 DATA_CHANNEL_NAME)

                rb_samples = mb._ring_buffers[self.uid].get_all()
                self.assertEqual(rb_samples[0].values,
                                 {"v0": 42, "v1": -7})
                self.assertAlmostEqual(rb_samples[1].t_ms, 2.0, places=6)

                record = mb.read_record(self.uid)
                self.assertTrue(record["success"])
                samples_out = [s for seg in record["segments"]
                               for s in seg["samples"]]
                self.assertEqual(len(samples_out), 2)
                self.assertEqual(samples_out[1]["values"]["v0"], 43)

                exported = mb.export_csv(self.uid)
                self.assertTrue(exported["success"])
                self.assertEqual(exported["count"], 2)
            finally:
                mb.stop(self.uid)

        self.assertGreaterEqual(fake.stop_calls, 1)
        self.assertEqual(mb.get_status(self.uid)["transport"], "rtt_plus")

    def test_rtt_plus_accepts_partial_config_writes(self):
        fake = FakeRttBackend(samples=b"")

        def send_partial(uid, data, channel=None):
            fake.sent.append((channel, bytes(data)))
            if channel == 1 and bytes(data)[:2] == b"OM":
                fake._append(1, encode_config_ack(seq=1, status=0))
            return {"success": True, "bytes_written": min(len(data), 5)}

        fake.send = send_partial
        mb, mod = self._make_monitor(fake)
        with mock.patch.dict(sys.modules, {"core.rtt_backend": mod}):
            try:
                result = mb.start(self.uid, transport="rtt_plus", rate_hz=100)
                self.assertTrue(result["success"], result)
                sent_bytes = b"".join(data[:min(len(data), 5)]
                                      for channel, data in fake.sent
                                      if channel == 1)
                self.assertEqual(sent_bytes[:2], b"OM")
                self.assertEqual(len(sent_bytes), 8 + 2 * 8)
            finally:
                mb.stop(self.uid)

    def test_legacy_rtt_parser_uses_common_commit_and_ws_shape(self):
        seen = []
        fake = FakeRttBackend()
        mb, mod = self._make_monitor(fake)
        frame = struct.pack("<IB", 250, 2) + bytes([0]) + struct.pack("<f", 1.5) \
            + bytes([1]) + struct.pack("<f", -2.5)
        buf = bytearray(frame)
        pending = []
        mb._ring_buffers[self.uid] = mb_mod.RingBuffer(10)
        mb._recorders[self.uid] = mb_mod.SessionRecorder(self.tmp, self.uid)
        mb._recorders[self.uid].open_session(mb._variables[self.uid])
        with mock.patch.object(mb_mod.event_manager, "emit",
                               side_effect=lambda event, data: seen.append((event, data))):
            mb._parse_rtt_frames(self.uid, buf, pending)
            self.assertEqual(pending[0]["values"],
                             [{"id": "v0", "value": 1.5}, {"id": "v1", "value": -2.5}])
            mb._emit_samples(self.uid, pending)
        self.assertEqual(len(buf), 0)
        self.assertEqual(len(mb._ring_buffers[self.uid]), 1)
        self.assertTrue(seen)
        self.assertEqual(seen[0][0], "monitor.sample")
        self.assertEqual(seen[0][1]["ids"], ["v0", "v1"])
        mb._recorders[self.uid].close()

    def test_recorder_coerces_legacy_float_values_for_integer_types(self):
        from core.session_recorder import SessionRecorder

        rec = SessionRecorder(self.tmp, "coerce")
        variables = [
            MonitoredVariable(id="a", name="counter", address=0x20000000,
                              type="uint32", size=4),
            MonitoredVariable(id="b", name="wave", address=0x20000004,
                              type="int16", size=2),
            MonitoredVariable(id="c", name="level", address=0x20000008,
                              type="float", size=4),
        ]
        rec.open_session(variables)
        rec.append(10.0, {"a": 42.0, "b": -5000.0, "c": 0.5})
        rec.close()
        segments = rec.read_range()
        values = segments[0]["samples"][0][1]
        self.assertEqual(values, {"a": 42, "b": -5000, "c": 0.5})

    def test_handshake_skips_old_frames_and_keeps_frames_after_ack(self):
        ack = encode_config_ack(seq=1, status=0)
        old = encode_sample(99, 100, struct.pack("<Ih", 1, 2))
        new = encode_sample(7, 200, struct.pack("<Ih", 3, 4))
        chunks = [
            {"seq": 1, "channel": 1, "data": old},
            {"seq": 2, "channel": 1, "data": ack + new},
        ]

        class StaleFake:
            def get_capture_stats(self, uid):
                return {"next_seq": 1}

            def send(self, uid, data, channel=None):
                return {"success": True, "bytes_written": len(data)}

            def read_capture(self, uid, since=0, max_bytes=65536, channel=None):
                selected = [c for c in chunks
                            if c["seq"] >= since and (channel is None or c["channel"] == channel)]
                return {
                    "success": True,
                    "chunks": [
                        {"seq": c["seq"], "channel": c["channel"],
                         "data": base64.b64encode(c["data"]).decode("ascii")}
                        for c in selected
                    ],
                    "cursor": 3,
                    "session_reset": False,
                }

        mb, mod = self._make_monitor(FakeRttBackend())
        mod.rtt_backend = StaleFake()
        up = [{"index": 1, "name": DATA_CHANNEL_NAME, "size": 64}]
        down = [{"index": 1, "name": CONFIG_CHANNEL_NAME, "size": 64}]
        with mock.patch.dict(sys.modules, {"core.rtt_backend": mod}):
            init = mb._rtt_plus_handshake(self.uid, mb._variables[self.uid], up, down)
        self.assertEqual(init["start_cursor"], 3)
        self.assertEqual([f.seq for f in init["pending_frames"]], [7])


if __name__ == "__main__":
    unittest.main(verbosity=2)
