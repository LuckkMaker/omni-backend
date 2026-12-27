"""Frame encoding, CRC-16/CCITT-FALSE and incremental stream parsing."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .constants import (
    CRC_SIZE,
    FRAME_MAGIC,
    HEADER_SIZE,
    MAX_PAYLOAD,
    PROTOCOL_VERSION,
)


class ProtocolError(ValueError):
    """Raised when bytes do not form a valid protocol frame or payload."""


def crc16_ccitt_false(data: bytes | bytearray | memoryview) -> int:
    """CRC-16/CCITT-FALSE: init 0xFFFF, poly 0x1021, no reflection, no xorout."""

    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def _checked_uint(value: int, bits: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError(f"{name} must be an integer")
    if not 0 <= value < (1 << bits):
        raise ProtocolError(f"{name} out of uint{bits} range: {value}")
    return value


@dataclass(frozen=True, slots=True)
class Frame:
    """Decoded protocol frame."""

    flags: int
    seq: int
    msg_id: int
    payload: bytes = b""
    version: int = PROTOCOL_VERSION

    def encode(self) -> bytes:
        return encode_frame(
            self.flags,
            self.seq,
            self.msg_id,
            self.payload,
            version=self.version,
        )


def encode_frame(
    flags: int,
    seq: int,
    msg_id: int,
    payload: bytes = b"",
    *,
    version: int = PROTOCOL_VERSION,
) -> bytes:
    """Encode one frame; payload must fit in 256 bytes."""

    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ProtocolError("payload must be bytes-like")
    payload_bytes = bytes(payload)
    if len(payload_bytes) > MAX_PAYLOAD:
        raise ProtocolError(
            f"payload too large: {len(payload_bytes)} > {MAX_PAYLOAD}"
        )
    _checked_uint(version, 8, "version")
    _checked_uint(flags, 8, "flags")
    _checked_uint(seq, 16, "seq")
    _checked_uint(msg_id, 16, "msg_id")
    header = struct.pack(
        "<HBBHHH",
        0x4D4F,
        version,
        flags,
        seq,
        msg_id,
        len(payload_bytes),
    )
    body = header + payload_bytes
    crc = crc16_ccitt_false(body[2:])
    return body + struct.pack("<H", crc)


def decode_frame(data: bytes) -> Frame:
    """Decode exactly one complete frame; raises ProtocolError when invalid."""

    raw = bytes(data)
    if len(raw) < HEADER_SIZE + CRC_SIZE:
        raise ProtocolError("frame too short")
    magic, version, flags, seq, msg_id, payload_len = struct.unpack_from(
        "<HBBHHH", raw, 0
    )
    if magic != 0x4D4F:
        raise ProtocolError("bad magic")
    if payload_len > MAX_PAYLOAD:
        raise ProtocolError(f"payload length too large: {payload_len}")
    expected = HEADER_SIZE + payload_len + CRC_SIZE
    if len(raw) != expected:
        raise ProtocolError(
            f"frame length mismatch: {len(raw)} != {expected}"
        )
    body_end = HEADER_SIZE + payload_len
    (wire_crc,) = struct.unpack_from("<H", raw, body_end)
    calc_crc = crc16_ccitt_false(raw[2:body_end])
    if wire_crc != calc_crc:
        raise ProtocolError("CRC mismatch")
    return Frame(
        flags=flags,
        seq=seq,
        msg_id=msg_id,
        payload=raw[HEADER_SIZE:body_end],
        version=version,
    )


class FrameParser:
    """Incremental parser: handles fragmentation, coalescing and resync."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self.frames_parsed = 0
        self.discarded_bytes = 0
        self.crc_errors = 0
        self.length_errors = 0

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def reset(self) -> None:
        self._buffer.clear()

    def _discard_one(self) -> None:
        del self._buffer[:1]
        self.discarded_bytes += 1

    def feed(self, data: bytes | bytearray | memoryview) -> list[Frame]:
        """Feed arbitrary bytes and return every frame completed by them."""

        self._buffer.extend(data)
        frames: list[Frame] = []
        while True:
            buf = self._buffer
            index = buf.find(FRAME_MAGIC)
            if index < 0:
                keep = len(buf) if buf and buf[-1] == FRAME_MAGIC[0] else 0
                drop = len(buf) - keep
                if drop:
                    self.discarded_bytes += drop
                    del buf[:drop]
                break
            if index > 0:
                self.discarded_bytes += index
                del buf[:index]
            if len(buf) < HEADER_SIZE:
                break
            _, version, flags, seq, msg_id, payload_len = struct.unpack_from(
                "<HBBHHH", buf, 0
            )
            if version != PROTOCOL_VERSION:
                self._discard_one()
                continue
            if payload_len > MAX_PAYLOAD:
                self.length_errors += 1
                self._discard_one()
                continue
            total = HEADER_SIZE + payload_len + CRC_SIZE
            if len(buf) < total:
                break
            body_end = HEADER_SIZE + payload_len
            (wire_crc,) = struct.unpack_from("<H", buf, body_end)
            calc_crc = crc16_ccitt_false(buf[2:body_end])
            if wire_crc != calc_crc:
                self.crc_errors += 1
                self._discard_one()
                continue
            frames.append(
                Frame(
                    flags=flags,
                    seq=seq,
                    msg_id=msg_id,
                    payload=bytes(buf[HEADER_SIZE:body_end]),
                    version=version,
                )
            )
            del buf[:total]
            self.frames_parsed += 1
        return frames


def split_response(payload: bytes) -> tuple[int, bytes]:
    """Split a response payload into signed int16 result and remaining data."""

    if len(payload) < 2:
        raise ProtocolError("response payload shorter than result field")
    (result,) = struct.unpack_from("<h", payload, 0)
    return result, payload[2:]
