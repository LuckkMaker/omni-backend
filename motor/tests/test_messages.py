"""Payload models, parameter table, telemetry channels and JustFloat codecs."""

from __future__ import annotations

import math
import struct

import pytest

from omni_motor.protocol import (
    PARAM_SPECS,
    CHANNELS,
    JustFloatParser,
    ProtocolError,
    TraceArm,
    TraceStatus,
    build_get_param,
    build_get_status,
    build_set_mode,
    build_set_param,
    build_set_target,
    build_set_telemetry,
    build_trace_abort,
    build_trace_arm,
    build_trace_read,
    build_trace_status,
    decode_calib,
    decode_info,
    decode_justfloat_frame,
    decode_live_telemetry,
    decode_param_value,
    decode_status,
    decode_trace_read,
    decode_trace_status,
    encode_calib,
    encode_info,
    encode_justfloat_frame,
    encode_live_telemetry,
    encode_param_value,
    encode_status,
    encode_trace_read,
    encode_trace_status,
    split_mode_state,
    validate_param_value,
)
from omni_motor.protocol.messages import Calib, Info, Status
from omni_motor.protocol.params import (
    ParamType,
    check_vbus_pair,
    format_param_value,
)
from omni_motor.protocol.channels import justfloat_slots


def test_info_roundtrip() -> None:
    info = Info(
        fw_version="foc_irdt-0.1",
        board="irdt_v1.3",
        motor="d2208",
        capabilities=0x37,
    )
    raw = encode_info(info)
    assert len(raw) == 60
    assert decode_info(raw) == info
    assert info.supports(0x20)
    assert not Info(capabilities=0x17).supports(0x20)


def test_status_and_calib_roundtrip() -> None:
    status = Status(
        mode=4,
        state=4,
        calibrated=1,
        faults=0,
        position_rad=1.25,
        speed_rad_s=-2.5,
        iq=0.03,
        id=-0.001,
        iq_ref=0.031,
        pos_ref_rad=1.3,
        spd_ref_rad_s=-2.0,
        vbus_v=11.66,
        motor_c=0.0,
        driver_c=21.0,
        theta_elec=0.5,
        vd=0.01,
        vq=0.285,
    )
    raw = encode_status(status)
    assert len(raw) == 60
    decoded = decode_status(raw)
    assert decoded.mode == status.mode
    assert decoded.state == status.state
    assert decoded.calibrated == status.calibrated
    assert decoded.faults == status.faults
    assert decoded.position_rad == pytest.approx(status.position_rad, rel=1e-6)
    assert decoded.speed_rad_s == pytest.approx(status.speed_rad_s, rel=1e-6)
    assert decoded.iq == pytest.approx(status.iq, rel=1e-6)
    assert decoded.id == pytest.approx(status.id, rel=1e-6)
    assert decoded.iq_ref == pytest.approx(status.iq_ref, rel=1e-6)
    assert decoded.pos_ref_rad == pytest.approx(status.pos_ref_rad, rel=1e-6)
    assert decoded.spd_ref_rad_s == pytest.approx(status.spd_ref_rad_s, rel=1e-6)
    assert decoded.vbus_v == pytest.approx(status.vbus_v, rel=1e-6)
    assert decoded.motor_c == pytest.approx(status.motor_c, rel=1e-6)
    assert decoded.driver_c == pytest.approx(status.driver_c, rel=1e-6)
    assert decoded.theta_elec == pytest.approx(status.theta_elec, rel=1e-6)
    assert decoded.vd == pytest.approx(status.vd, rel=1e-6)
    assert decoded.vq == pytest.approx(status.vq, rel=1e-6)
    with pytest.raises(ProtocolError):
        decode_status(raw[:-1])

    calib = Calib(
        valid=1,
        direction=-1,
        angle_offset_rad=1.017,
        current_offset=(2069, 1962, 2094),
    )
    raw = encode_calib(calib)
    assert len(raw) == 16
    decoded_calib = decode_calib(raw)
    assert decoded_calib.valid == calib.valid
    assert decoded_calib.direction == calib.direction
    assert decoded_calib.angle_offset_rad == pytest.approx(
        calib.angle_offset_rad, rel=1e-6
    )
    assert decoded_calib.current_offset == calib.current_offset


def test_trace_status_and_read_roundtrip() -> None:
    status = TraceStatus(
        state=3,
        trigger_channel=0xFF,
        trigger_edge=1,
        channel_count=2,
        pre_samples=4,
        post_samples=8,
        channel_mask=0x0801,
        captured_samples=12,
        trigger_index=4,
        trigger_tick_ms=1234,
        dropped_samples=0,
        capacity_points=1024,
        sample_rate_hz=20000,
    )
    raw = encode_trace_status(status)
    assert len(raw) == 32
    assert decode_trace_status(raw) == status
    with pytest.raises(ProtocolError):
        decode_trace_status(raw + b"\x00")

    values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]
    raw = encode_trace_read(start_sample=10, channels=2, values=values)
    result = decode_trace_read(raw)
    assert result.start_sample == 10
    assert result.samples == 3
    assert result.channels == 2
    assert result.rows() == ((1.0, 2.0), (3.0, 4.0), (5.0, 6.0))
    with pytest.raises(ProtocolError):
        decode_trace_read(raw[:-1])
    with pytest.raises(ProtocolError):
        encode_trace_read(0, 2, [1.0])


def test_request_builder_payload_shapes() -> None:
    target = build_set_target(1, 2, 0.02)
    assert len(target.payload) == 8
    kind, value = struct.unpack("<B3xf", target.payload)
    assert kind == 2
    assert value == pytest.approx(0.02, rel=1e-6)

    set_param = build_set_param(2, 0x0013, 0.25)
    assert len(set_param.payload) == 6
    assert struct.unpack_from("<H", set_param.payload, 0) == (0x0013,)
    assert decode_param_value(0x0013, set_param.payload[2:]) == pytest.approx(
        0.25
    )

    get_param = build_get_param(3, 0x0010)
    assert get_param.payload == struct.pack("<H", 0x0010)
    assert build_get_status(4).payload == b""
    assert build_set_mode(5, 0).payload == b"\x00"

    assert build_set_telemetry(6, 50, 0xFFFF).payload == struct.pack(
        "<HH", 50, 0xFFFF
    )
    explicit = build_set_telemetry(7, 50, 0x0001, 1).payload
    assert len(explicit) == 5
    assert explicit[-1] == 1

    arm = build_trace_arm(
        8,
        channel_mask=0x0801,
        pre_samples=4,
        post_samples=8,
        trigger_channel=0xFF,
        trigger_edge=1,
        trigger_level=0.0,
    )
    assert len(arm.payload) == 16
    parsed = TraceArm.decode(arm.payload)
    assert parsed.channel_mask == 0x0801
    assert parsed.pre_samples == 4
    assert parsed.post_samples == 8
    assert parsed.trigger_channel == 0xFF
    assert build_trace_read(9, 12, 34).payload == struct.pack("<HH", 12, 34)
    assert build_trace_abort(10).payload == b""
    assert build_trace_status(11).payload == b""


def test_parameter_table_covers_contract_ranges() -> None:
    assert len(PARAM_SPECS) == 22
    assert {spec.param_id for spec in PARAM_SPECS.values()} == {
        0x0001, 0x0002, 0x0003, 0x0004,
        0x0010, 0x0011, 0x0012, 0x0013, 0x0014,
        0x0020, 0x0021, 0x0022, 0x0023, 0x0024,
        0x0030, 0x0031, 0x0032, 0x0033, 0x0034, 0x0035, 0x0036,
        0x0040,
    }
    for param_id, spec in PARAM_SPECS.items():
        raw = encode_param_value(param_id, spec.default)
        assert len(raw) == 4
        decoded = decode_param_value(param_id, raw)
        if spec.kind is ParamType.F32:
            assert float(decoded) == pytest.approx(float(spec.default), rel=1e-6)
        else:
            assert decoded == spec.default
        assert format_param_value(param_id, spec.default)
    assert PARAM_SPECS[0x0001].read_only
    assert PARAM_SPECS[0x0040].read_only
    assert not PARAM_SPECS[0x0013].read_only
    assert PARAM_SPECS[0x0013].kind is ParamType.F32
    assert PARAM_SPECS[0x0036].kind is ParamType.U32

    validate_param_value(0x0013, 0.01)
    validate_param_value(0x0013, 0.30)
    for bad in (0.009, 0.301, math.nan, math.inf):
        with pytest.raises(ProtocolError):
            validate_param_value(0x0013, bad)
    with pytest.raises(ProtocolError):
        validate_param_value(0x0024, 0.0)
    validate_param_value(0x0024, 0.001)
    with pytest.raises(ProtocolError):
        validate_param_value(0x0036, -1)
    with pytest.raises(ProtocolError):
        validate_param_value(0x0036, 1.5)  # type: ignore[arg-type]
    assert check_vbus_pair(0x0030, 16.5, {0x0030: 16.5, 0x0031: 9.0})
    assert not check_vbus_pair(0x0030, 9.0, {0x0030: 16.5, 0x0031: 9.0})
    assert not check_vbus_pair(0x0031, 17.0, {0x0030: 16.5, 0x0031: 9.0})


def test_channels_table_and_live_telemetry_codec() -> None:
    assert [c.channel_id for c in CHANNELS] == list(range(16))
    values = {0: 0.1, 11: 11.66}
    payload = encode_live_telemetry(1234, 0x0801, values)
    assert len(payload) == 8 + 2 * 4
    event = decode_live_telemetry(payload)
    assert event.tick_ms == 1234
    assert event.mask == 0x0801
    assert event.channel_ids == (0, 11)
    assert event.values[0] == pytest.approx(0.1)
    assert event.values[11] == pytest.approx(11.66)
    assert event.as_slots()[11] == pytest.approx(11.66)
    with pytest.raises(ProtocolError):
        decode_live_telemetry(payload[:-1])
    with pytest.raises(ProtocolError):
        encode_live_telemetry(0, 0x0801, {0: 0.1})
    assert split_mode_state(34.0) == (2, 2)
    assert split_mode_state(5.0) == (5, 0)


def test_justfloat_frame_and_stream_parser() -> None:
    slots = tuple(float(i) for i in range(16))
    frame = encode_justfloat_frame(slots)
    assert len(frame) == 68
    assert frame[-4:] == b"\x00\x00\x80\x7f"
    assert decode_justfloat_frame(frame) == slots
    with pytest.raises(ProtocolError):
        decode_justfloat_frame(frame[:-1])
    with pytest.raises(ProtocolError):
        decode_justfloat_frame(frame[:-1] + b"\x00")

    masked = justfloat_slots({1: 0.5, 11: 11.0}, mask=0x0003)
    assert masked[0] == 0.0
    assert masked[1] == 0.5
    assert masked[11] == 0.0

    second = encode_justfloat_frame(tuple(float(i) + 0.5 for i in range(16)))
    parser = JustFloatParser()
    out = []
    for byte in frame:
        out.extend(parser.feed(bytes([byte])))
    assert out == [slots]
    out = parser.feed(b"\x00\x01" + second)
    assert out == [tuple(float(i) + 0.5 for i in range(16))]
    assert parser.discarded_bytes >= 2
    assert parser.frames_parsed == 2
