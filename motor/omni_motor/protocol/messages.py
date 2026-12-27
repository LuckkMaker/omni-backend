"""Request builders and payload models for the M25 runtime contract v1."""

from __future__ import annotations

import math
import struct
from collections.abc import Sequence
from dataclasses import dataclass

from .constants import (
    Capability,
    Flags,
    MsgId,
)
from .frame import Frame, ProtocolError, split_response
from .params import encode_param_value

INFO_LENGTH = 60
STATUS_LENGTH = 60
CALIB_LENGTH = 16
TRACE_STATUS_LENGTH = 32
TRACE_ARM_LENGTH = 16
TRACE_READ_LENGTH = 4
TRACE_READ_HEADER_LENGTH = 8


def _check_int(value: int, bits: int, name: str, *, signed: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError(f"{name} must be an integer")
    if signed:
        low, high = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    else:
        low, high = 0, (1 << bits) - 1
    if not low <= value <= high:
        raise ProtocolError(f"{name} out of range: {value}")
    return value


def _finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolError(f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ProtocolError(f"{name} must be finite")
    return number


def _fixed_ascii(value: str, size: int, name: str) -> bytes:
    try:
        raw = value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ProtocolError(f"{name} must be ASCII") from exc
    if len(raw) > size:
        raise ProtocolError(f"{name} exceeds {size} bytes")
    return raw.ljust(size, b"\x00")


def _parse_ascii(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("ascii", errors="replace")


def pack_result(result: int | Result, data: bytes = b"") -> bytes:
    """Response payload = int16 result + data."""

    code = int(result)
    _check_int(code, 16, "result", signed=True)
    return struct.pack("<h", code) + data


def parse_response(frame: Frame) -> tuple[int, bytes]:
    """Return (result_code, payload_after_result) for a RESPONSE frame."""

    if frame.flags != int(Flags.RESPONSE):
        raise ProtocolError(f"expected RESPONSE frame, flags=0x{frame.flags:02X}")
    return split_response(frame.payload)


@dataclass(frozen=True, slots=True)
class Info:
    proto_major: int = 1
    proto_minor: int = 0
    axis_count: int = 1
    max_payload: int = 256
    fw_version: str = "foc_irdt-0.1"
    board: str = "irdt_v1.3"
    motor: str = "d2208"
    capabilities: int = 0

    @property
    def protocol_major(self) -> int:
        return self.proto_major

    def supports(self, capability: Capability | int) -> bool:
        return bool(self.capabilities & int(capability))

    def encode(self) -> bytes:
        return struct.pack(
            "<BBBBHH16s16s16sI",
            _check_int(self.proto_major, 8, "proto_major"),
            _check_int(self.proto_minor, 8, "proto_minor"),
            _check_int(self.axis_count, 8, "axis_count"),
            0,
            _check_int(self.max_payload, 16, "max_payload"),
            0,
            _fixed_ascii(self.fw_version, 16, "fw_version"),
            _fixed_ascii(self.board, 16, "board"),
            _fixed_ascii(self.motor, 16, "motor"),
            _check_int(self.capabilities, 32, "capabilities"),
        )

    @classmethod
    def decode(cls, data: bytes) -> Info:
        if len(data) != INFO_LENGTH:
            raise ProtocolError(f"info_t must be {INFO_LENGTH} bytes")
        (
            proto_major,
            proto_minor,
            axis_count,
            _reserved,
            max_payload,
            _reserved2,
            fw_version,
            board,
            motor,
            capabilities,
        ) = struct.unpack("<BBBBHH16s16s16sI", data)
        return cls(
            proto_major=proto_major,
            proto_minor=proto_minor,
            axis_count=axis_count,
            max_payload=max_payload,
            fw_version=_parse_ascii(fw_version),
            board=_parse_ascii(board),
            motor=_parse_ascii(motor),
            capabilities=capabilities,
        )


@dataclass(frozen=True, slots=True)
class Status:
    mode: int
    state: int
    calibrated: int
    faults: int
    position_rad: float
    speed_rad_s: float
    iq: float
    id: float
    iq_ref: float
    pos_ref_rad: float
    spd_ref_rad_s: float
    vbus_v: float
    motor_c: float
    driver_c: float
    theta_elec: float
    vd: float
    vq: float

    def encode(self) -> bytes:
        return struct.pack(
            "<BBBBI13f",
            _check_int(self.mode, 8, "mode"),
            _check_int(self.state, 8, "state"),
            _check_int(self.calibrated, 8, "calibrated"),
            0,
            _check_int(self.faults, 32, "faults"),
            float(self.position_rad),
            float(self.speed_rad_s),
            float(self.iq),
            float(self.id),
            float(self.iq_ref),
            float(self.pos_ref_rad),
            float(self.spd_ref_rad_s),
            float(self.vbus_v),
            float(self.motor_c),
            float(self.driver_c),
            float(self.theta_elec),
            float(self.vd),
            float(self.vq),
        )

    @classmethod
    def decode(cls, data: bytes) -> Status:
        if len(data) != STATUS_LENGTH:
            raise ProtocolError(f"status_t must be {STATUS_LENGTH} bytes")
        values = struct.unpack("<BBBBI13f", data)
        return cls(
            mode=values[0],
            state=values[1],
            calibrated=values[2],
            faults=values[4],
            position_rad=values[5],
            speed_rad_s=values[6],
            iq=values[7],
            id=values[8],
            iq_ref=values[9],
            pos_ref_rad=values[10],
            spd_ref_rad_s=values[11],
            vbus_v=values[12],
            motor_c=values[13],
            driver_c=values[14],
            theta_elec=values[15],
            vd=values[16],
            vq=values[17],
        )


@dataclass(frozen=True, slots=True)
class Calib:
    valid: int
    direction: int
    angle_offset_rad: float
    current_offset: tuple[int, int, int]

    def encode(self) -> bytes:
        offsets = tuple(
            _check_int(v, 16, "current_offset") for v in self.current_offset
        )
        if len(offsets) != 3:
            raise ProtocolError("current_offset needs three entries")
        return struct.pack(
            "<BbHf3HH",
            _check_int(self.valid, 8, "valid"),
            _check_int(self.direction, 8, "direction", signed=True),
            0,
            _finite(self.angle_offset_rad, "angle_offset_rad"),
            offsets[0],
            offsets[1],
            offsets[2],
            0,
        )

    @classmethod
    def decode(cls, data: bytes) -> Calib:
        if len(data) != CALIB_LENGTH:
            raise ProtocolError(f"calib_t must be {CALIB_LENGTH} bytes")
        (
            valid,
            direction,
            _reserved,
            angle_offset_rad,
            offset0,
            offset1,
            offset2,
            _reserved2,
        ) = struct.unpack("<BbHf3HH", data)
        return cls(
            valid=valid,
            direction=direction,
            angle_offset_rad=angle_offset_rad,
            current_offset=(offset0, offset1, offset2),
        )


@dataclass(frozen=True, slots=True)
class TraceArm:
    channel_mask: int
    pre_samples: int
    post_samples: int
    trigger_channel: int
    trigger_edge: int
    trigger_level: float

    def encode(self) -> bytes:
        return struct.pack(
            "<IHHBBHf",
            _check_int(self.channel_mask, 32, "channel_mask"),
            _check_int(self.pre_samples, 16, "pre_samples"),
            _check_int(self.post_samples, 16, "post_samples"),
            _check_int(self.trigger_channel, 8, "trigger_channel"),
            _check_int(self.trigger_edge, 8, "trigger_edge"),
            0,
            _finite(self.trigger_level, "trigger_level"),
        )

    @classmethod
    def decode(cls, data: bytes) -> TraceArm:
        if len(data) != TRACE_ARM_LENGTH:
            raise ProtocolError(f"TRACE_ARM payload must be {TRACE_ARM_LENGTH} bytes")
        (
            channel_mask,
            pre_samples,
            post_samples,
            trigger_channel,
            trigger_edge,
            _reserved,
            trigger_level,
        ) = struct.unpack("<IHHBBHf", data)
        return cls(
            channel_mask=channel_mask,
            pre_samples=pre_samples,
            post_samples=post_samples,
            trigger_channel=trigger_channel,
            trigger_edge=trigger_edge,
            trigger_level=trigger_level,
        )


@dataclass(frozen=True, slots=True)
class TraceStatus:
    state: int
    trigger_channel: int
    trigger_edge: int
    channel_count: int
    pre_samples: int
    post_samples: int
    channel_mask: int
    captured_samples: int
    trigger_index: int
    trigger_tick_ms: int
    dropped_samples: int
    capacity_points: int
    sample_rate_hz: int

    def encode(self) -> bytes:
        return struct.pack(
            "<BBBBHHIIIIIHH",
            _check_int(self.state, 8, "state"),
            _check_int(self.trigger_channel, 8, "trigger_channel"),
            _check_int(self.trigger_edge, 8, "trigger_edge"),
            _check_int(self.channel_count, 8, "channel_count"),
            _check_int(self.pre_samples, 16, "pre_samples"),
            _check_int(self.post_samples, 16, "post_samples"),
            _check_int(self.channel_mask, 32, "channel_mask"),
            _check_int(self.captured_samples, 32, "captured_samples"),
            _check_int(self.trigger_index, 32, "trigger_index"),
            _check_int(self.trigger_tick_ms, 32, "trigger_tick_ms"),
            _check_int(self.dropped_samples, 32, "dropped_samples"),
            _check_int(self.capacity_points, 16, "capacity_points"),
            _check_int(self.sample_rate_hz, 16, "sample_rate_hz"),
        )

    @classmethod
    def decode(cls, data: bytes) -> TraceStatus:
        if len(data) != TRACE_STATUS_LENGTH:
            raise ProtocolError(
                f"trace_status must be {TRACE_STATUS_LENGTH} bytes"
            )
        values = struct.unpack("<BBBBHHIIIIIHH", data)
        return cls(
            state=values[0],
            trigger_channel=values[1],
            trigger_edge=values[2],
            channel_count=values[3],
            pre_samples=values[4],
            post_samples=values[5],
            channel_mask=values[6],
            captured_samples=values[7],
            trigger_index=values[8],
            trigger_tick_ms=values[9],
            dropped_samples=values[10],
            capacity_points=values[11],
            sample_rate_hz=values[12],
        )


@dataclass(frozen=True, slots=True)
class TraceReadResult:
    start_sample: int
    samples: int
    channels: int
    values: tuple[float, ...]

    def rows(self) -> tuple[tuple[float, ...], ...]:
        if self.channels == 0:
            return ()
        return tuple(
            self.values[i * self.channels : (i + 1) * self.channels]
            for i in range(self.samples)
        )


def encode_info(info: Info) -> bytes:
    return info.encode()


def decode_info(data: bytes) -> Info:
    return Info.decode(data)


def encode_status(status: Status) -> bytes:
    return status.encode()


def decode_status(data: bytes) -> Status:
    return Status.decode(data)


def encode_calib(calib: Calib) -> bytes:
    return calib.encode()


def decode_calib(data: bytes) -> Calib:
    return Calib.decode(data)


def encode_trace_status(status: TraceStatus) -> bytes:
    return status.encode()


def decode_trace_status(data: bytes) -> TraceStatus:
    return TraceStatus.decode(data)


def encode_trace_read(
    start_sample: int, channels: int, values: Sequence[float]
) -> bytes:
    """Encode TRACE_READ response data (without result field)."""

    if channels <= 0:
        raise ProtocolError("channels must be positive")
    flat = tuple(float(v) for v in values)
    if len(flat) % channels != 0:
        raise ProtocolError("trace values count is not a multiple of channels")
    samples = len(flat) // channels
    header = struct.pack(
        "<IHH",
        _check_int(start_sample, 32, "start_sample"),
        _check_int(samples, 16, "samples"),
        _check_int(channels, 16, "channels"),
    )
    return header + struct.pack(f"<{len(flat)}f", *flat)


def decode_trace_read(data: bytes) -> TraceReadResult:
    if len(data) < TRACE_READ_HEADER_LENGTH:
        raise ProtocolError("TRACE_READ response shorter than header")
    start_sample, samples, channels = struct.unpack_from("<IHH", data, 0)
    if channels == 0:
        raise ProtocolError("TRACE_READ channels must be positive")
    expected = TRACE_READ_HEADER_LENGTH + samples * channels * 4
    if len(data) != expected:
        raise ProtocolError(
            f"TRACE_READ length {len(data)} != {expected}"
        )
    count = samples * channels
    values = (
        struct.unpack_from(f"<{count}f", data, TRACE_READ_HEADER_LENGTH)
        if count
        else ()
    )
    return TraceReadResult(
        start_sample=start_sample,
        samples=samples,
        channels=channels,
        values=tuple(values),
    )


def build_ping(seq: int) -> Frame:
    return _request(seq, MsgId.PING)


def build_get_info(seq: int) -> Frame:
    return _request(seq, MsgId.GET_INFO)


def build_get_status(seq: int) -> Frame:
    return _request(seq, MsgId.GET_STATUS)


def build_set_mode(seq: int, mode: int) -> Frame:
    return _request(seq, MsgId.SET_MODE, struct.pack("<B", _check_int(mode, 8, "mode")))


def build_set_target(seq: int, kind: int, value: float) -> Frame:
    payload = struct.pack(
        "<B3xf", _check_int(kind, 8, "kind"), _finite(value, "value")
    )
    return _request(seq, MsgId.SET_TARGET, payload)


def build_get_param(seq: int, param_id: int) -> Frame:
    return _request(
        seq, MsgId.GET_PARAM, struct.pack("<H", _check_int(param_id, 16, "param_id"))
    )


def build_set_param(seq: int, param_id: int, value: float | int) -> Frame:
    payload = struct.pack(
        "<H", _check_int(param_id, 16, "param_id")
    ) + encode_param_value(param_id, value)
    return _request(seq, MsgId.SET_PARAM, payload)


def build_clear_fault(seq: int) -> Frame:
    return _request(seq, MsgId.CLEAR_FAULT)


def build_calib_get(seq: int) -> Frame:
    return _request(seq, MsgId.CALIB_GET)


def build_calib_save(seq: int) -> Frame:
    return _request(seq, MsgId.CALIB_SAVE)


def build_set_telemetry(
    seq: int,
    rate_hz: int,
    mask: int,
    format: int | None = None,
) -> Frame:
    """4-byte legacy binary payload when format is None, else 5-byte payload."""

    payload = struct.pack(
        "<HH",
        _check_int(rate_hz, 16, "rate_hz"),
        _check_int(mask, 16, "mask"),
    )
    if format is not None:
        payload += struct.pack("<B", _check_int(format, 8, "format"))
    return _request(seq, MsgId.SET_TELEMETRY, payload)


def build_trace_arm(
    seq: int,
    channel_mask: int,
    pre_samples: int,
    post_samples: int,
    trigger_channel: int = 0xFF,
    trigger_edge: int = 1,
    trigger_level: float = 0.0,
) -> Frame:
    arm = TraceArm(
        channel_mask=channel_mask,
        pre_samples=pre_samples,
        post_samples=post_samples,
        trigger_channel=trigger_channel,
        trigger_edge=trigger_edge,
        trigger_level=trigger_level,
    )
    return _request(seq, MsgId.TRACE_ARM, arm.encode())


def build_trace_read(seq: int, start_sample: int, max_samples: int) -> Frame:
    payload = struct.pack(
        "<HH",
        _check_int(start_sample, 16, "start_sample"),
        _check_int(max_samples, 16, "max_samples"),
    )
    return _request(seq, MsgId.TRACE_READ, payload)


def build_trace_abort(seq: int) -> Frame:
    return _request(seq, MsgId.TRACE_ABORT)


def build_trace_status(seq: int) -> Frame:
    return _request(seq, MsgId.TRACE_STATUS)


def _request(seq: int, msg_id: int, payload: bytes = b"") -> Frame:
    return Frame(
        flags=int(Flags.REQUEST),
        seq=_check_int(seq, 16, "seq"),
        msg_id=_check_int(int(msg_id), 16, "msg_id"),
        payload=payload,
    )
