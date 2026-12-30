"""Runtime parameter table and typed value codecs (contract §6)."""

from __future__ import annotations

import math
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from .frame import ProtocolError


class ParamType(str, Enum):
    F32 = "f32"
    U32 = "u32"


@dataclass(frozen=True, slots=True)
class ParamSpec:
    param_id: int
    name: str
    kind: ParamType
    unit: str
    read_only: bool
    default: float | int
    minimum: float | int | None = None
    maximum: float | int | None = None
    exclusive_min: bool = False


def _rw(
    param_id: int,
    name: str,
    kind: ParamType,
    unit: str,
    default: float | int,
    minimum: float | int | None = None,
    maximum: float | int | None = None,
    *,
    exclusive_min: bool = False,
) -> ParamSpec:
    return ParamSpec(
        param_id=param_id,
        name=name,
        kind=kind,
        unit=unit,
        read_only=False,
        default=default,
        minimum=minimum,
        maximum=maximum,
        exclusive_min=exclusive_min,
    )


def _ro(
    param_id: int,
    name: str,
    kind: ParamType,
    unit: str,
    default: float | int,
) -> ParamSpec:
    return ParamSpec(
        param_id=param_id,
        name=name,
        kind=kind,
        unit=unit,
        read_only=True,
        default=default,
    )


PARAM_SPECS: dict[int, ParamSpec] = {
    spec.param_id: spec
    for spec in (
        _ro(0x0001, "POLE_PAIRS", ParamType.F32, "pairs", 7.0),
        _ro(0x0002, "RS_OHM", ParamType.F32, "ohm", 5.55),
        _ro(0x0003, "LS_H", ParamType.F32, "H", 0.00265),
        _ro(0x0004, "CURRENT_BANDWIDTH_HZ", ParamType.F32, "Hz", 150.0),
        _rw(0x0010, "SPEED_KP", ParamType.F32, "A/(rad/s)", 0.075, 0.0),
        _rw(0x0011, "SPEED_KI", ParamType.F32, "A/rad", 2.0, 0.0),
        _rw(0x0012, "SPEED_RAMP_RPS2", ParamType.F32, "rad/s^2", 30.0, 0.0),
        _rw(0x0013, "CURRENT_LIMIT_A", ParamType.F32, "A", 0.25, 0.01, 0.30),
        _rw(
            0x0014,
            "SPEED_CURRENT_LIMIT_A",
            ParamType.F32,
            "A",
            0.10,
            0.01,
            0.30,
        ),
        _rw(0x0020, "POSITION_KP", ParamType.F32, "rad/s per rad", 0.8, 0.0),
        _rw(0x0021, "POSITION_KI", ParamType.F32, "rad/s per rad/s", 0.25, 0.0),
        _rw(
            0x0022,
            "POSITION_SPEED_KP",
            ParamType.F32,
            "A/(rad/s)",
            0.010,
            0.0,
        ),
        _rw(0x0023, "POSITION_SPEED_KI", ParamType.F32, "A/rad", 0.5, 0.0),
        _rw(
            0x0024,
            "POSITION_SPEED_LIMIT_RPS",
            ParamType.F32,
            "rad/s",
            10.0,
            0.0,
            exclusive_min=True,
        ),
        _rw(0x0030, "VBUS_OV_V", ParamType.F32, "V", 16.5, 12.0, 20.0),
        _rw(0x0031, "VBUS_UV_V", ParamType.F32, "V", 9.0, 5.0, 12.0),
        _rw(0x0032, "MOTOR_MAX_C", ParamType.F32, "degC", 80.0, 40.0, 120.0),
        _rw(0x0033, "DRIVER_MAX_C", ParamType.F32, "degC", 70.0, 40.0, 120.0),
        _rw(0x0034, "OVERCURRENT_A", ParamType.F32, "A", 0.5, 0.1, 5.0),
        _rw(0x0035, "MAX_SPEED_RPM", ParamType.F32, "rpm", 600.0, 60.0, 6000.0),
        _rw(0x0036, "WATCHDOG_MS", ParamType.U32, "ms", 500, 0, 5000),
        _ro(0x0040, "ENCODER_TRIGGER_ERRORS", ParamType.U32, "count", 0),
    )
}

PARAM_BY_NAME = {spec.name: spec for spec in PARAM_SPECS.values()}


def _check_finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolError("value must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise ProtocolError("value must be finite")
    return number


def validate_param_value(param_id: int, value: float | int) -> None:
    """Raise ProtocolError when value violates type or declared range.

    Unknown/read-only checks are caller-owned so they can map to ENOENT/EPERM.
    """

    spec = PARAM_SPECS.get(param_id)
    if spec is None:
        raise ProtocolError(f"unknown parameter 0x{param_id:04X}")
    if spec.kind is ParamType.F32:
        number = _check_finite(value)
    else:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ProtocolError("u32 parameter requires an integer")
        if not 0 <= value <= 0xFFFFFFFF:
            raise ProtocolError("u32 parameter out of range")
        number = value
    low = spec.minimum
    high = spec.maximum
    if spec.kind is ParamType.F32:
        # Compare in the same binary32 domain as the wire/device values.
        if low is not None:
            low = struct.unpack("<f", struct.pack("<f", float(low)))[0]
        if high is not None:
            high = struct.unpack("<f", struct.pack("<f", float(high)))[0]
    if low is not None:
        if spec.exclusive_min:
            if number <= low:
                raise ProtocolError(
                    f"{spec.name} must be > {low}"
                )
        elif number < low:
            raise ProtocolError(f"{spec.name} must be >= {low}")
    if high is not None and number > high:
        raise ProtocolError(f"{spec.name} must be <= {high}")


def encode_param_value(param_id: int, value: float | int) -> bytes:
    """Encode a validated 4-byte little-endian parameter value."""

    spec = PARAM_SPECS.get(param_id)
    if spec is None:
        raise ProtocolError(f"unknown parameter 0x{param_id:04X}")
    validate_param_value(param_id, value)
    if spec.kind is ParamType.F32:
        return struct.pack("<f", float(value))
    return struct.pack("<I", int(value))


def decode_param_value(param_id: int, raw: bytes) -> float | int:
    """Decode a 4-byte little-endian parameter value."""

    spec = PARAM_SPECS.get(param_id)
    if spec is None:
        raise ProtocolError(f"unknown parameter 0x{param_id:04X}")
    if len(raw) != 4:
        raise ProtocolError("parameter value must be exactly 4 bytes")
    if spec.kind is ParamType.F32:
        return struct.unpack("<f", raw)[0]
    return struct.unpack("<I", raw)[0]


def format_param_value(param_id: int, value: float | int) -> str:
    """Human-readable SI value used by backend logs/tests."""

    spec = PARAM_SPECS[param_id]
    if spec.kind is ParamType.U32:
        return f"{int(value)} {spec.unit}".strip()
    number = float(value)
    if spec.unit:
        return f"{number:.6g} {spec.unit}"
    return f"{number:.6g}"


def check_vbus_pair(
    param_id: int, value: float | int, current: Mapping[int, float | int]
) -> bool:
    """Return True when VBUS_OV_V > VBUS_UV_V holds after applying param."""

    candidate = dict(current)
    candidate[param_id] = value
    ov = float(candidate.get(0x0030, 16.5))
    uv = float(candidate.get(0x0031, 9.0))
    return ov > uv
