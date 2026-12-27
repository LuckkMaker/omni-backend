"""JSON-friendly projections of protocol dataclasses."""

from __future__ import annotations

from ..protocol import (
    CHANNELS,
    Calib,
    Fault,
    Info,
    LiveTelemetry,
    Mode,
    RunState,
    Status,
)
from ..protocol.params import ParamSpec

MODE_NAMES = {
    int(Mode.STOP): "STOP",
    int(Mode.OPENLOOP): "OPENLOOP",
    int(Mode.CURRENT): "CURRENT",
    int(Mode.SPEED): "SPEED",
    int(Mode.POSITION): "POSITION",
}
STATE_NAMES = {
    int(RunState.STOP): "STOP",
    int(RunState.ALIGN): "ALIGN",
    int(RunState.RUN_CURRENT): "RUN_CURRENT",
    int(RunState.RUN_SPEED): "RUN_SPEED",
    int(RunState.RUN_POSITION): "RUN_POSITION",
    int(RunState.FAULT): "FAULT",
}


def fault_names(mask: int) -> list[str]:
    return [item.name for item in Fault if mask & int(item)]


def info_to_dict(info: Info) -> dict[str, object]:
    return {
        "proto_major": info.proto_major,
        "proto_minor": info.proto_minor,
        "axis_count": info.axis_count,
        "max_payload": info.max_payload,
        "fw_version": info.fw_version,
        "board": info.board,
        "motor": info.motor,
        "capabilities": info.capabilities,
        "capability_names": [
            name
            for bit, name in (
                (1 << 0, "CURRENT"),
                (1 << 1, "SPEED"),
                (1 << 2, "POSITION"),
                (1 << 3, "SAVE_CALIB"),
                (1 << 4, "LIVE_TELEMETRY"),
                (1 << 5, "TRACE"),
                (1 << 6, "OPENLOOP"),
            )
            if info.capabilities & bit
        ],
    }


def status_to_dict(status: Status) -> dict[str, object]:
    return {
        "mode": status.mode,
        "mode_name": MODE_NAMES.get(status.mode, "UNKNOWN"),
        "state": status.state,
        "state_name": STATE_NAMES.get(status.state, "UNKNOWN"),
        "calibrated": status.calibrated,
        "faults": status.faults,
        "fault_names": fault_names(status.faults),
        "position_rad": status.position_rad,
        "speed_rad_s": status.speed_rad_s,
        "iq": status.iq,
        "id": status.id,
        "iq_ref": status.iq_ref,
        "pos_ref_rad": status.pos_ref_rad,
        "spd_ref_rad_s": status.spd_ref_rad_s,
        "vbus_v": status.vbus_v,
        "motor_c": status.motor_c,
        "driver_c": status.driver_c,
        "theta_elec": status.theta_elec,
        "vd": status.vd,
        "vq": status.vq,
    }


def calib_to_dict(calib: Calib) -> dict[str, object]:
    return {
        "valid": calib.valid,
        "direction": calib.direction,
        "angle_offset_rad": calib.angle_offset_rad,
        "current_offset": list(calib.current_offset),
    }


def telemetry_frame_to_dict(telemetry: LiveTelemetry) -> dict[str, object]:
    """16-slot values array (mask defines which slots are valid)."""

    return {
        "tick_ms": telemetry.tick_ms,
        "mask": telemetry.mask,
        "values": list(telemetry.as_slots()),
    }


def param_to_dict(spec: ParamSpec, value: float | int) -> dict[str, object]:
    return {
        "id": spec.param_id,
        "name": spec.name,
        "kind": spec.kind.value,
        "unit": spec.unit,
        "access": "RO" if spec.read_only else "RW",
        "default": spec.default,
        "minimum": spec.minimum,
        "maximum": spec.maximum,
        "exclusive_min": spec.exclusive_min,
        "value": value,
    }


def channels_to_dict() -> list[dict[str, object]]:
    return [
        {"id": spec.channel_id, "name": spec.name, "unit": spec.unit}
        for spec in CHANNELS
    ]
