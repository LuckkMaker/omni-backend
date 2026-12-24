"""Monitor RTT+ protocol codec tests (no probe or RTT session required)."""

import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.monitor_rtt_plus import (  # noqa: E402
    CONFIG_ENTRY_SIZE,
    CONFIG_CHANNEL_NAME,
    DATA_CHANNEL_NAME,
    HEADER_SIZE,
    MAGIC,
    TYPE_CONFIG,
    TYPE_CONFIG_ACK,
    TYPE_SAMPLE,
    FrameStream,
    SampleTimeline,
    decode_sample,
    encode_config,
    encode_config_ack,
    encode_sample,
    parse_config,
)


class RttPlusCodecTest(unittest.TestCase):
    def setUp(self):
        self.sizes = [1, 2, 4]
        self.types = ["uint8", "int16", "float"]

    def test_channel_names_are_omni_owned(self):
        self.assertEqual(DATA_CHANNEL_NAME, "omni_monitor_data")
        self.assertEqual(CONFIG_CHANNEL_NAME, "omni_monitor_config")
        self.assertNotIn("JScope", DATA_CHANNEL_NAME + CONFIG_CHANNEL_NAME)

    def test_config_layout(self):
        raw = encode_config([(0x20000010, 4), (0x20000020, 2)], seq=7)
        self.assertEqual(raw[:2], MAGIC)
        magic, version, kind, length, seq = struct.unpack_from("<2sBBHH", raw)
        self.assertEqual((magic, version, kind, seq), (MAGIC, 1, TYPE_CONFIG, 7))
        self.assertEqual(length, 2 * CONFIG_ENTRY_SIZE)
        self.assertEqual(len(raw), HEADER_SIZE + length)
        self.assertEqual(raw[HEADER_SIZE:HEADER_SIZE + 8],
                         struct.pack("<IHH", 0x20000010, 4, 0))

        stream = FrameStream([4, 2])
        frames = stream.feed(raw)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].type, TYPE_CONFIG)
        self.assertEqual(parse_config(frames[0]),
                         [(0x20000010, 4), (0x20000020, 2)])

    def test_config_rejects_bad_entries(self):
        for entries in ([], [(0x20000000, 8)], [(0x100000000, 4)]):
            with self.assertRaises(ValueError):
                encode_config(entries)

    def test_ack_roundtrip(self):
        raw = encode_config_ack(seq=9, status=3)
        frames = FrameStream(self.sizes).feed(raw)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].type, TYPE_CONFIG_ACK)
        self.assertEqual(frames[0].seq, 9)
        self.assertEqual(frames[0].payload, b"\x03")

    def test_sample_roundtrip_and_split_reads(self):
        values = struct.pack("<Bhf", 0xFF, -2, 1.5)
        raw = encode_sample(seq=11, timestamp_us=123456, values=values)
        frames = []
        stream = FrameStream(self.sizes)
        for offset in range(0, len(raw)):
            frames.extend(stream.feed(raw[offset:offset + 1]))
        self.assertEqual(len(frames), 1)
        ts, decoded = decode_sample(frames[0], self.types)
        self.assertEqual(ts, 123456)
        self.assertEqual(decoded[0], 0xFF)
        self.assertEqual(decoded[1], -2)
        self.assertAlmostEqual(decoded[2], 1.5, places=6)

    def test_multiple_samples_in_one_read(self):
        raw = b"".join(
            encode_sample(i, 1000 + i * 10, struct.pack("<Bhf", i, -i, float(i)))
            for i in range(3)
        )
        frames = FrameStream(self.sizes).feed(raw)
        self.assertEqual([f.seq for f in frames], [0, 1, 2])
        self.assertEqual(decode_sample(frames[2], self.types)[1][0], 2)

    def test_resync_after_garbage_and_truncated_frame(self):
        full = encode_sample(1, 2000, struct.pack("<Bhf", 7, -8, 9.5))
        # Junk ending in 'O' plus a cut frame; only the trailing complete frame
        # should survive.
        raw = b"\x11\x22\x33" + b"O" + full[:5] + full
        stream = FrameStream(self.sizes)
        frames = stream.feed(raw)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].seq, 1)
        self.assertGreater(stream.discarded_bytes, 0)

    def test_bad_header_is_skipped_until_next_magic(self):
        good = encode_sample(4, 10, struct.pack("<Bhf", 1, 2, 3.0))
        bad = bytearray(good)
        bad[2] = 99  # unsupported version
        stream = FrameStream(self.sizes)
        frames = stream.feed(bytes(bad) + good)
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0].type, TYPE_SAMPLE)
        self.assertGreater(stream.malformed_frames, 0)

    def test_wrong_sample_length_is_rejected(self):
        raw = struct.pack("<2sBBHH", MAGIC, 1, TYPE_SAMPLE, 8, 1) + b"12345678"
        stream = FrameStream(self.sizes)
        frames = stream.feed(raw)
        self.assertEqual(frames, [])
        self.assertGreater(stream.discarded_bytes, 0)

    def test_timeline_wrap_gap_and_backward_jump(self):
        timeline = SampleTimeline()
        t0, gap0 = timeline.push(0xFFFE, 0xFFFFF000)
        self.assertEqual((t0, gap0), (0, 0))
        t1, gap1 = timeline.push(0xFFFF, 0xFFFFFFF0)
        self.assertEqual((t1, gap1), (0xFF0, 0))
        t2, gap2 = timeline.push(0x0002, 0x10)  # seq 0 missing, u32 wrapped
        self.assertEqual(t2, 0x1010)
        self.assertEqual(gap2, 2)
        self.assertEqual(timeline.missing_frames, 2)
        t3, _ = timeline.push(0x0003, 0x0)  # clock moved backwards
        self.assertEqual(t3, t2)
        self.assertEqual(timeline.backward_jumps, 1)

    def test_decode_rejects_wrong_type(self):
        frame = FrameStream(self.sizes).feed(encode_config_ack(1))[0]
        with self.assertRaises(ValueError):
            decode_sample(frame, self.types)


if __name__ == "__main__":
    unittest.main(verbosity=2)
