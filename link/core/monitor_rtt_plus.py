"""Monitor RTT+ v1 wire protocol.

The protocol is OMNI-owned. It carries a host-configured variable table and
raw sample values on SEGGER RTT, but is not wire-compatible with SEGGER
J-Scope. Keeping this code free of hardware access makes the framing rules
testable without a probe.
"""

import struct
from dataclasses import dataclass
from typing import Iterable, Optional, Sequence


MAGIC = b"OM"
VERSION = 1
TYPE_CONFIG = 1
TYPE_CONFIG_ACK = 2
TYPE_SAMPLE = 3

HEADER_FMT = "<2sBBHH"
HEADER_SIZE = struct.calcsize(HEADER_FMT)
CONFIG_ENTRY_FMT = "<IHH"
CONFIG_ENTRY_SIZE = struct.calcsize(CONFIG_ENTRY_FMT)
ACK_SIZE = 1
MAX_PAYLOAD = 0xFFFF

DATA_CHANNEL_NAME = "omni_monitor_data"
CONFIG_CHANNEL_NAME = "omni_monitor_config"

TYPE_FORMATS = {
    "int8": ("<b", 1),
    "uint8": ("<B", 1),
    "int16": ("<h", 2),
    "uint16": ("<H", 2),
    "int32": ("<i", 4),
    "uint32": ("<I", 4),
    "float": ("<f", 4),
}
SUPPORTED_SIZES = (1, 2, 4)


@dataclass
class Frame:
    type: int
    seq: int
    payload: bytes


def _make_frame(frame_type: int, seq: int, payload: bytes) -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("RTT+ payload too large")
    return struct.pack(HEADER_FMT, MAGIC, VERSION, frame_type,
                       len(payload), seq & 0xFFFF) + payload


def _validate_entries(entries: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for address, size in entries:
        if not 0 <= int(address) <= 0xFFFFFFFF:
            raise ValueError("RTT+ address must fit in 32 bits")
        if int(size) not in SUPPORTED_SIZES:
            raise ValueError("RTT+ variable size must be 1, 2 or 4 bytes")
        out.append((int(address), int(size)))
    if not out:
        raise ValueError("RTT+ variable table is empty")
    if len(out) * CONFIG_ENTRY_SIZE > MAX_PAYLOAD:
        raise ValueError("RTT+ variable table too large")
    return out


def encode_config(entries: Iterable[tuple[int, int]], seq: int = 0) -> bytes:
    """Encode the variable table sent from host to firmware."""
    items = _validate_entries(entries)
    payload = b"".join(struct.pack(CONFIG_ENTRY_FMT, addr, size, 0)
                       for addr, size in items)
    return _make_frame(TYPE_CONFIG, seq, payload)


def parse_config(frame: Frame) -> list[tuple[int, int]]:
    if frame.type != TYPE_CONFIG:
        raise ValueError("not a RTT+ config frame")
    payload = frame.payload
    if not payload or len(payload) % CONFIG_ENTRY_SIZE:
        raise ValueError("invalid RTT+ config payload length")
    out = []
    for offset in range(0, len(payload), CONFIG_ENTRY_SIZE):
        address, size, _reserved = struct.unpack_from(CONFIG_ENTRY_FMT, payload, offset)
        if size not in SUPPORTED_SIZES:
            raise ValueError("unsupported RTT+ variable size")
        out.append((address, size))
    return out


def encode_config_ack(seq: int, status: int = 0) -> bytes:
    return _make_frame(TYPE_CONFIG_ACK, seq, bytes((status & 0xFF,)))


def encode_sample(seq: int, timestamp_us: int, values: bytes) -> bytes:
    payload = struct.pack("<I", int(timestamp_us) & 0xFFFFFFFF) + bytes(values)
    return _make_frame(TYPE_SAMPLE, seq, payload)


class FrameStream:
    """Reassemble RTT+ frames from an arbitrary byte stream.

    RTT reads and writes do not preserve message boundaries. The magic and
    length fields let this parser recover after wrapped capture chunks or a
    dropped byte without inventing samples from misaligned data.
    """

    def __init__(self, sizes: Optional[Sequence[int]] = None):
        self._sizes = None if sizes is None else list(sizes)
        if self._sizes is not None:
            if any(s not in SUPPORTED_SIZES for s in self._sizes):
                raise ValueError("RTT+ variable size must be 1, 2 or 4 bytes")
            self._sample_length = 4 + sum(self._sizes)
        else:
            self._sample_length = None
        self._buffer = bytearray()
        self.discarded_bytes = 0
        self.malformed_frames = 0

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def _valid_length(self, frame_type: int, length: int) -> bool:
        if frame_type == TYPE_CONFIG:
            return length > 0 and length % CONFIG_ENTRY_SIZE == 0
        if frame_type == TYPE_CONFIG_ACK:
            return length == ACK_SIZE
        if frame_type == TYPE_SAMPLE:
            if self._sample_length is not None:
                return length == self._sample_length
            return length >= 4
        return False

    def _discard_prefix(self, count: int) -> None:
        if count <= 0:
            return
        del self._buffer[:count]
        self.discarded_bytes += count

    def feed(self, data: bytes) -> list[Frame]:
        self._buffer.extend(data)
        frames: list[Frame] = []

        while True:
            if len(self._buffer) < len(MAGIC):
                break
            pos = self._buffer.find(MAGIC)
            if pos < 0:
                # Keep a trailing 'O' because it may start the magic split
                # across two RTT reads.
                keep = 1 if self._buffer[-1:] == MAGIC[:1] else 0
                self._discard_prefix(len(self._buffer) - keep)
                break
            if pos:
                self._discard_prefix(pos)
                continue
            if len(self._buffer) < HEADER_SIZE:
                break

            magic, version, frame_type, length, seq = struct.unpack_from(
                HEADER_FMT, self._buffer)
            if (magic != MAGIC or version != VERSION
                    or not self._valid_length(frame_type, length)):
                self.malformed_frames += 1
                self._discard_prefix(1)
                continue
            total = HEADER_SIZE + length
            if len(self._buffer) < total:
                break
            payload = bytes(self._buffer[HEADER_SIZE:total])
            del self._buffer[:total]
            frames.append(Frame(frame_type, seq, payload))

        return frames


def decode_sample(frame: Frame, types: Sequence[str]) -> tuple[int, list]:
    """Decode a sample frame using the Monitor variable types."""
    if frame.type != TYPE_SAMPLE:
        raise ValueError("not a RTT+ sample frame")
    expected = 4
    formats = []
    for typ in types:
        if typ not in TYPE_FORMATS:
            raise ValueError(f"unsupported RTT+ value type: {typ}")
        fmt, size = TYPE_FORMATS[typ]
        formats.append(fmt)
        expected += size
    if len(frame.payload) != expected:
        raise ValueError("RTT+ sample payload length does not match types")
    timestamp_us = struct.unpack_from("<I", frame.payload, 0)[0]
    values = []
    offset = 4
    for fmt in formats:
        size = struct.calcsize(fmt)
        values.append(struct.unpack_from(fmt, frame.payload, offset)[0])
        offset += size
    return timestamp_us, values


class SampleTimeline:
    """Track sequence gaps and produce a monotonic relative microsecond time."""

    def __init__(self):
        self._last_seq: Optional[int] = None
        self._last_raw_ts: Optional[int] = None
        self._elapsed_us = 0
        self.missing_frames = 0
        self.backward_jumps = 0

    def push(self, seq: int, timestamp_us: int) -> tuple[int, int]:
        seq &= 0xFFFF
        timestamp_us &= 0xFFFFFFFF
        missing = 0
        if self._last_seq is not None:
            gap = (seq - self._last_seq - 1) & 0xFFFF
            if gap:
                missing = gap
                self.missing_frames += gap
        self._last_seq = seq

        if self._last_raw_ts is not None:
            delta = (timestamp_us - self._last_raw_ts) & 0xFFFFFFFF
            if delta > 0x80000000:
                # The firmware or probe reset its clock. Stay monotonic and
                # expose the anomaly instead of plotting a time jump backwards.
                self.backward_jumps += 1
                delta = 0
            self._elapsed_us += delta
        self._last_raw_ts = timestamp_us
        return self._elapsed_us, missing
