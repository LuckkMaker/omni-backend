import os
import struct
import sys
import unittest

LINK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, LINK_DIR)

from core.monitor_jscope import (  # noqa: E402
    JScopeRttPlusStream, JScopeRttStream, encode_rtt_plus_config,
    parse_jscope_rtt_channel, parse_rtt_plus_reply,
)


class JScopeProtocolTest(unittest.TestCase):
    def test_parse_rtt_channel_and_stream_without_timestamp(self):
        fmt = parse_jscope_rtt_channel("JScope_I4I4I4I4")
        self.assertIsNotNone(fmt)
        self.assertEqual(fmt.tokens, ["I4", "I4", "I4", "I4"])
        self.assertFalse(fmt.has_timestamp)
        stream = JScopeRttStream(fmt, rate_hz=1000)
        raw = struct.pack("<4i", 1, -5000, 1, 37)
        # split across arbitrary RTT read boundaries
        out = stream.feed(raw[:5]) + stream.feed(raw[5:])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], 0.0)
        self.assertEqual(out[0][1], [1, -5000, 1, 37])
        out2 = stream.feed(struct.pack("<4i", 2, -8000, 0, 38))
        self.assertEqual(out2[0][0], 1.0)

    def test_parse_rtt_timestamp_channel(self):
        fmt = parse_jscope_rtt_channel("JScope_T4I2F4")
        self.assertIsNotNone(fmt)
        self.assertTrue(fmt.has_timestamp)
        self.assertEqual(fmt.sizes, [2, 4])
        self.assertIsNone(parse_jscope_rtt_channel("Terminal"))
        self.assertIsNone(parse_jscope_rtt_channel("JScope_BAD"))
        stream = JScopeRttStream(fmt)
        payload = (struct.pack("<Ih", 1000, -5) + struct.pack("<f", 1.5) +
                   struct.pack("<Ih", 2500, 6) + struct.pack("<f", 2.5))
        out = stream.feed(payload)
        self.assertEqual(len(out), 2)
        self.assertAlmostEqual(out[0][0], 0.0)
        self.assertAlmostEqual(out[1][0], 1.5)
        self.assertEqual(out[1][1], [6, 2.5])

    def test_encode_rtt_plus_config_has_zero_terminator(self):
        data = encode_rtt_plus_config([(0x20000004, 4), (0x20000008, 2)])
        self.assertEqual(len(data), 3 * 16)
        addr, size, reserved = struct.unpack_from("<QII", data, 0)
        self.assertEqual((addr, size, reserved), (0x20000004, 4, 0))
        self.assertEqual(data[-16:], b"\0" * 16)
        with self.assertRaises(ValueError):
            encode_rtt_plus_config([])
        with self.assertRaises(ValueError):
            encode_rtt_plus_config([(0x20000004, 8)])

    def test_reply_and_fixed_sample_stream(self):
        self.assertEqual(parse_rtt_plus_reply(b"\0" * 256), (True, None))
        ok, err = parse_rtt_plus_reply(b"Timeout\0" + b"\0" * 248)
        self.assertFalse(ok)
        self.assertEqual(err, "Timeout")
        stream = JScopeRttPlusStream(["int16", "float", "uint8", "uint32"])
        frame = struct.pack("<Ih", 1000, -5) + struct.pack("<f", 1.5) + bytes([1])
        frame += struct.pack("<I", 42)
        # 4 bytes ts + 2 + 4 + 1 + 4 = 15 bytes
        self.assertEqual(stream.sample_length, 15)
        self.assertEqual(stream.feed(frame[:7]), [])
        out = stream.feed(frame[7:])
        self.assertEqual(out, [(1000, [-5, 1.5, 1, 42])])


if __name__ == "__main__":
    unittest.main(verbosity=2)
