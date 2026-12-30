"""SEGGER J-Scope RTT / RTT-Plus wire helpers used by Monitor.

This module is protocol-only (no probe access), so both channel-name based
RTT streams and RTT-Plus config/reply framing can be tested offline.
"""

from dataclasses import dataclass
import struct
from typing import Sequence

from core.monitor_rtt_plus import TYPE_FORMATS


JSCOPE_RTT_PLUS_DATA_CHANNEL = "JScope_Data_t"
JSCOPE_RTT_PLUS_CONFIG_CHANNEL = "JScope_Config"
JSCOPE_RTT_PLUS_REPLY_SIZE = 256
JSCOPE_RTT_PLUS_ENTRY_FMT = "<QII"
JSCOPE_RTT_PLUS_ENTRY_SIZE = struct.calcsize(JSCOPE_RTT_PLUS_ENTRY_FMT)

_RTT_CODE_FORMATS = {
    "I1": "<b", "U1": "<B",
    "I2": "<h", "U2": "<H",
    "I4": "<i", "U4": "<I",
    "F4": "<f",
}


def _type_size(typ: str) -> int:
    if typ not in TYPE_FORMATS:
        raise ValueError(f"unsupported J-Scope value type: {typ}")
    return struct.calcsize(TYPE_FORMATS[typ][0])


def encode_rtt_plus_config(entries: Sequence[tuple[int, int]]) -> bytes:
    """Encode J-Scope's (addr:u64,size:u32,reserved:u32) table + zero entry."""
    if not entries:
        raise ValueError("J-Scope RTT-Plus variable table is empty")
    out = bytearray()
    for address, size in entries:
        if not 0 <= int(address) <= 0xFFFFFFFFFFFFFFFF:
            raise ValueError("J-Scope RTT-Plus address out of range")
        if int(size) not in (1, 2, 4):
            raise ValueError("J-Scope RTT-Plus variable size must be 1, 2 or 4")
        out.extend(struct.pack(JSCOPE_RTT_PLUS_ENTRY_FMT,
                               int(address), int(size), 0))
    out.extend(struct.pack(JSCOPE_RTT_PLUS_ENTRY_FMT, 0, 0, 0))
    return bytes(out)


def parse_rtt_plus_reply(data: bytes) -> tuple[bool, str | None]:
    """Parse the 256-byte RTT-Plus reply. Empty first byte means success."""
    if not data:
        return False, "empty J-Scope RTT-Plus reply"
    if data[0] == 0:
        return True, None
    raw = bytes(data).split(b"\0", 1)[0]
    if not raw or len(raw) > 128 or any(b < 32 or b > 126 for b in raw):
        return False, "firmware returned a non-text reply"
    message = raw.decode("ascii") or "firmware rejected J-Scope config"
    return False, message


def decode_jscope_values(raw: bytes, types: Sequence[str]) -> list:
    values = []
    offset = 0
    for typ in types:
        if typ not in TYPE_FORMATS:
            raise ValueError(f"unsupported value type: {typ}")
        fmt, size = TYPE_FORMATS[typ]
        if offset + size > len(raw):
            raise ValueError("J-Scope sample payload is short")
        values.append(struct.unpack_from(fmt, raw, offset)[0])
        offset += size
    if offset != len(raw):
        raise ValueError("J-Scope sample payload length mismatch")
    return values


@dataclass
class JScopeRttFormat:
    """Decoded `JScope_<type...>` channel name."""
    tokens: list[str]
    formats: list[str]
    sizes: list[int]
    has_timestamp: bool


def parse_jscope_rtt_channel(name: str | None) -> JScopeRttFormat | None:
    """Parse `JScope_I4I4I4I4` / `JScope_T4I4...` channel names."""
    if not name or not name.startswith("JScope_"):
        return None
    rest = name[len("JScope_"):]
    if not rest or len(rest) % 2:
        return None
    tokens = [rest[i:i + 2] for i in range(0, len(rest), 2)]
    has_timestamp = False
    if tokens and tokens[0] in ("T4", "T8"):
        has_timestamp = tokens[0] == "T4"
        if not has_timestamp:
            return None
        tokens = tokens[1:]
    if not tokens or any(tok not in _RTT_CODE_FORMATS for tok in tokens):
        return None
    formats = [_RTT_CODE_FORMATS[tok] for tok in tokens]
    sizes = [struct.calcsize(fmt) for fmt in formats]
    return JScopeRttFormat(tokens=list(tokens), formats=formats,
                           sizes=sizes, has_timestamp=has_timestamp)


class JScopeRttStream:
    """Reassemble fixed-width J-Scope RTT samples from an RTT byte stream."""

    def __init__(self, fmt: JScopeRttFormat, rate_hz: float = 1000.0):
        self._fmt = fmt
        self._sample_len = sum(fmt.sizes) + (4 if fmt.has_timestamp else 0)
        self._buffer = bytearray()
        self._rate_hz = rate_hz if rate_hz > 0 else 1000.0
        self._seq = 0
        self._elapsed_us = 0
        self._last_raw_ts: int | None = None
        self.malformed_frames = 0
        self.discarded_bytes = 0
        self.missing_frames = 0
        self.backward_jumps = 0

    def feed(self, data: bytes) -> list[tuple[float, list]]:
        self._buffer.extend(data)
        out: list[tuple[float, list]] = []
        while len(self._buffer) >= self._sample_len:
            offset = 0
            if self._fmt.has_timestamp:
                raw_ts = struct.unpack_from("<I", self._buffer, 0)[0]
                offset = 4
                if self._last_raw_ts is not None:
                    delta = (raw_ts - self._last_raw_ts) & 0xFFFFFFFF
                    if delta > 0x80000000:
                        self.backward_jumps += 1
                        delta = 0
                    self._elapsed_us += delta
                self._last_raw_ts = raw_ts
                t_ms = self._elapsed_us / 1000.0
            else:
                t_ms = self._seq * (1000.0 / self._rate_hz)
            vals = []
            pos = offset
            for fmt in self._fmt.formats:
                size = struct.calcsize(fmt)
                vals.append(struct.unpack_from(fmt, self._buffer, pos)[0])
                pos += size
            del self._buffer[:self._sample_len]
            out.append((t_ms, vals))
            self._seq += 1
        return out


class JScopeRttPlusStream:
    """Fixed-size J-Scope RTT-Plus samples: timestamp + raw typed values."""

    def __init__(self, types: Sequence[str]):
        self._types = list(types)
        self._sample_len = 4 + sum(_type_size(t) for t in self._types)
        self._buffer = bytearray()
        self.malformed_frames = 0
        self.discarded_bytes = 0

    @property
    def sample_length(self) -> int:
        return self._sample_len

    def feed(self, data: bytes) -> list[tuple[int, list]]:
        self._buffer.extend(data)
        out: list[tuple[int, list]] = []
        while len(self._buffer) >= self._sample_len:
            timestamp_us = struct.unpack_from("<I", self._buffer, 0)[0]
            raw = bytes(self._buffer[4:self._sample_len])
            del self._buffer[:self._sample_len]
            out.append((timestamp_us, decode_jscope_values(raw, self._types)))
        return out
