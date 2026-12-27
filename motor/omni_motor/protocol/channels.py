"""Live telemetry channels, binary telemetry frames and JustFloat/VOFA+."""

from __future__ import annotations

import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .constants import (
    CHANNEL_COUNT,
    CHANNEL_MASK_ALL,
    JUSTFLOAT_CHANNELS,
    JUSTFLOAT_FRAME_SIZE,
    JUSTFLOAT_MAX_RATE_HZ,
    JUSTFLOAT_TAIL,
    MAX_TELEMETRY_BYTES_PER_S,
    TELEMETRY_FORMAT_BINARY,
    TELEMETRY_FORMAT_JUSTFLOAT,
    TELEMETRY_RATE_MAX_HZ,
    Result,
)
from .frame import ProtocolError


@dataclass(frozen=True, slots=True)
class ChannelSpec:
    channel_id: int
    name: str
    unit: str


CHANNELS: tuple[ChannelSpec, ...] = (
    ChannelSpec(0, "ia", "A"),
    ChannelSpec(1, "ib", "A"),
    ChannelSpec(2, "ic", "A"),
    ChannelSpec(3, "id", "A"),
    ChannelSpec(4, "iq", "A"),
    ChannelSpec(5, "iq_ref", "A"),
    ChannelSpec(6, "theta_elec", "rad"),
    ChannelSpec(7, "position_rad", "rad"),
    ChannelSpec(8, "speed_rad_s", "rad/s"),
    ChannelSpec(9, "pos_ref_rad", "rad"),
    ChannelSpec(10, "spd_ref_rad_s", "rad/s"),
    ChannelSpec(11, "vbus_v", "V"),
    ChannelSpec(12, "motor_c", "degC"),
    ChannelSpec(13, "driver_c", "degC"),
    ChannelSpec(14, "faults", "bitmap"),
    ChannelSpec(15, "mode_state", "mode+16*state"),
)
CHANNEL_BY_ID = {spec.channel_id: spec for spec in CHANNELS}


def _u32(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError(f"{name} must be an integer")
    if not 0 <= value <= 0xFFFFFFFF:
        raise ProtocolError(f"{name} out of uint32 range: {value}")
    return value


@dataclass(frozen=True, slots=True)
class LiveTelemetry:
    """Decoded live telemetry event (msg_id 0x0100, flags EVENT)."""

    tick_ms: int
    mask: int
    samples: tuple[tuple[int, float], ...]

    @property
    def values(self) -> dict[int, float]:
        return dict(self.samples)

    @property
    def channel_ids(self) -> tuple[int, ...]:
        return tuple(channel_id for channel_id, _ in self.samples)

    def as_slots(self) -> tuple[float, ...]:
        """Return values in a fixed 16-slot array (unset channels are 0.0)."""

        slots = [0.0] * CHANNEL_COUNT
        for channel_id, value in self.samples:
            slots[channel_id] = value
        return tuple(slots)


def encode_live_telemetry(
    tick_ms: int, mask: int, values: Mapping[int, float]
) -> bytes:
    """Encode the payload (not the full frame) of one binary telemetry event."""

    _u32(tick_ms, "tick_ms")
    _u32(mask, "mask")
    if mask & ~CHANNEL_MASK_ALL:
        raise ProtocolError("telemetry mask includes unknown channels")
    selected = [
        channel_id
        for channel_id in range(CHANNEL_COUNT)
        if mask & (1 << channel_id)
    ]
    samples: list[float] = []
    for channel_id in selected:
        if channel_id not in values:
            raise ProtocolError(f"missing telemetry channel {channel_id}")
        samples.append(float(values[channel_id]))
    return struct.pack("<II", tick_ms, mask) + struct.pack(
        f"<{len(samples)}f", *samples
    )


def decode_live_telemetry(payload: bytes) -> LiveTelemetry:
    """Decode a binary telemetry event payload (after frame header)."""

    if len(payload) < 8:
        raise ProtocolError("telemetry payload shorter than 8 bytes")
    tick_ms, mask = struct.unpack_from("<II", payload, 0)
    if mask & ~CHANNEL_MASK_ALL:
        raise ProtocolError("telemetry mask includes unknown channels")
    selected = [
        channel_id
        for channel_id in range(CHANNEL_COUNT)
        if mask & (1 << channel_id)
    ]
    expected = 8 + 4 * len(selected)
    if len(payload) != expected:
        raise ProtocolError(
            f"telemetry payload length {len(payload)} != {expected}"
        )
    values = (
        struct.unpack_from(f"<{len(selected)}f", payload, 8)
        if selected
        else ()
    )
    return LiveTelemetry(
        tick_ms=tick_ms,
        mask=mask,
        samples=tuple(zip(selected, values, strict=True)),
    )


def split_mode_state(value: float) -> tuple[int, int]:
    """Decode channel 15: mode = int(v) % 16, state = int(v) // 16."""

    raw = int(value)
    if raw < 0:
        raise ProtocolError("mode_state channel must be non-negative")
    return raw % 16, raw // 16


def telemetry_error(rate_hz: int, mask: int, fmt: int) -> Result | None:
    """Validate SET_TELEMETRY fields; return a wire error or None."""

    if isinstance(mask, bool) or not isinstance(mask, int) or not 0 <= mask <= 0xFFFF:
        return Result.EINVAL
    if isinstance(rate_hz, bool) or not isinstance(rate_hz, int) or rate_hz < 0:
        return Result.EINVAL
    if fmt not in (TELEMETRY_FORMAT_BINARY, TELEMETRY_FORMAT_JUSTFLOAT):
        return Result.EINVAL
    if rate_hz == 0:
        return None
    if fmt == TELEMETRY_FORMAT_JUSTFLOAT:
        if rate_hz > JUSTFLOAT_MAX_RATE_HZ:
            return Result.ERANGE
        if rate_hz * 68 > MAX_TELEMETRY_BYTES_PER_S:
            return Result.ERANGE
        return None
    if rate_hz > TELEMETRY_RATE_MAX_HZ:
        return Result.ERANGE
    bytes_per_frame = 20 + 4 * mask.bit_count()
    if rate_hz * bytes_per_frame > MAX_TELEMETRY_BYTES_PER_S:
        return Result.ERANGE
    return None


def justfloat_slots(values: Mapping[int, float], mask: int = CHANNEL_MASK_ALL) -> tuple[float, ...]:
    """Build the 16 fixed JustFloat slots; masked-off or absent channels are 0."""

    slots = [0.0] * JUSTFLOAT_CHANNELS
    for channel_id in range(JUSTFLOAT_CHANNELS):
        if mask & (1 << channel_id) and channel_id in values:
            slots[channel_id] = float(values[channel_id])
    return tuple(slots)


def encode_justfloat_frame(slots: Sequence[float]) -> bytes:
    """Encode 16 little-endian floats + 00 00 80 7F tail."""

    if len(slots) != JUSTFLOAT_CHANNELS:
        raise ProtocolError("JustFloat requires exactly 16 slots")
    return struct.pack(f"<{JUSTFLOAT_CHANNELS}f", *[float(v) for v in slots]) + JUSTFLOAT_TAIL


def decode_justfloat_frame(data: bytes) -> tuple[float, ...]:
    """Decode one complete 68-byte JustFloat frame."""

    if len(data) != JUSTFLOAT_FRAME_SIZE:
        raise ProtocolError(
            f"JustFloat frame must be {JUSTFLOAT_FRAME_SIZE} bytes"
        )
    if data[-4:] != JUSTFLOAT_TAIL:
        raise ProtocolError("bad JustFloat tail")
    return struct.unpack(f"<{JUSTFLOAT_CHANNELS}f", data[:64])


class JustFloatParser:
    """Incremental JustFloat stream parser (68-byte fixed frames + tail resync)."""

    def __init__(self) -> None:
        self._buffer = bytearray()
        self.frames_parsed = 0
        self.discarded_bytes = 0

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def reset(self) -> None:
        self._buffer.clear()

    def feed(self, data: bytes | bytearray | memoryview) -> list[tuple[float, ...]]:
        self._buffer.extend(data)
        frames: list[tuple[float, ...]] = []
        while len(self._buffer) >= JUSTFLOAT_FRAME_SIZE:
            candidate = bytes(self._buffer[:JUSTFLOAT_FRAME_SIZE])
            if candidate[-4:] != JUSTFLOAT_TAIL:
                del self._buffer[:1]
                self.discarded_bytes += 1
                continue
            vals = struct.unpack(
                f"<{JUSTFLOAT_CHANNELS}f", candidate[:64]
            )
            frames.append(tuple(vals))
            del self._buffer[:JUSTFLOAT_FRAME_SIZE]
            self.frames_parsed += 1
        return frames
