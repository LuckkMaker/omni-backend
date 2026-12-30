"""FakeMotorDevice contract tests: state machine, telemetry, JustFloat, TRACE."""

from __future__ import annotations

import struct

import pytest

from omni_motor.protocol import (
    Fault,
    Flags,
    Frame,
    FrameParser,
    JustFloatParser,
    Mode,
    MsgId,
    ProtocolError,
    Result,
    TraceState,
    build_calib_save,
    build_clear_fault,
    build_get_info,
    build_get_param,
    build_get_status,
    build_ping,
    build_set_mode,
    build_set_param,
    build_set_target,
    build_set_telemetry,
    build_trace_abort,
    build_trace_arm,
    build_trace_read,
    build_trace_status,
    decode_info,
    decode_justfloat_frame,
    decode_live_telemetry,
    decode_param_value,
    decode_status,
    decode_trace_read,
    decode_trace_status,
)
from omni_motor.testing.fake_device import FakeMotorDevice


def _frames_from(raw: bytes) -> list[Frame]:
    parser = FrameParser()
    frames = parser.feed(raw)
    return frames


def _call(device: FakeMotorDevice, frame: Frame) -> tuple[int, bytes]:
    raw = device.receive(frame.encode())
    frames = _frames_from(raw)
    assert len(frames) == 1, f"expected one response, got {len(frames)}"
    response = frames[0]
    assert response.flags == int(Flags.RESPONSE)
    assert response.seq == frame.seq
    assert response.msg_id == frame.msg_id
    (result,) = struct.unpack_from("<h", response.payload, 0)
    return int(result), response.payload[2:]


def _raw_set_param(seq: int, param_id: int, raw_value: bytes) -> Frame:
    return Frame(
        flags=0,
        seq=seq,
        msg_id=int(MsgId.SET_PARAM),
        payload=struct.pack("<H", param_id) + raw_value,
    )


def test_info_status_and_params() -> None:
    device = FakeMotorDevice()
    result, data = _call(device, build_ping(1))
    assert result == 0
    assert struct.unpack("<I", data) == (0,)

    result, data = _call(device, build_get_info(2))
    assert result == 0
    info = decode_info(data)
    assert info.proto_major == 1
    assert info.fw_version == "foc_irdt-0.1"
    assert info.board == "irdt_v1.3"
    assert info.motor == "d2208"
    assert info.capabilities == 0x37
    assert info.supports(0x20)

    result, data = _call(device, build_get_status(3))
    assert result == 0
    status = decode_status(data)
    assert status.mode == 0
    assert status.state == 0
    assert status.calibrated == 1
    assert status.faults == 0
    assert status.vbus_v == pytest.approx(11.66, abs=1e-5)
    assert status.driver_c == pytest.approx(21.0, abs=1e-5)

    result, data = _call(device, build_get_param(4, 0x0010))
    assert result == 0
    assert decode_param_value(0x0010, data) == pytest.approx(0.075, rel=1e-6)
    assert _call(device, build_get_param(5, 0x9999))[0] == int(Result.ENOENT)

    assert _call(device, build_set_param(6, 0x0001, 8.0))[0] == int(Result.EPERM)
    result, _ = _call(device, build_set_param(7, 0x0013, 0.30))
    assert result == 0
    result, data = _call(device, build_get_param(8, 0x0013))
    assert result == 0
    assert decode_param_value(0x0013, data) == pytest.approx(0.30, rel=1e-6)

    # Range / finite checks bypass the builder's validation with raw frames.
    assert _call(
        device, _raw_set_param(9, 0x0013, struct.pack("<f", 0.31))
    )[0] == int(Result.ERANGE)
    assert _call(
        device, _raw_set_param(10, 0x0013, struct.pack("<f", float("nan")))
    )[0] == int(Result.ERANGE)
    assert _call(
        device, _raw_set_param(11, 0x9999, struct.pack("<I", 0))
    )[0] == int(Result.ENOENT)
    # Cross-field rule: VBUS_OV_V must stay > VBUS_UV_V.
    assert _call(device, build_set_param(12, 0x0031, 12.0))[0] == 0
    assert _call(device, build_set_param(13, 0x0030, 12.0))[0] == int(
        Result.ERANGE
    )
    with pytest.raises(ProtocolError):
        build_set_param(14, 0x0013, 0.5)


def test_state_machine_target_and_link_timeout() -> None:
    device = FakeMotorDevice()
    assert _call(device, build_set_mode(1, Mode.CURRENT))[0] == int(Result.EPERM)
    assert _call(device, build_set_target(2, Mode.CURRENT, 0.5))[0] == int(
        Result.ERANGE
    )
    assert _call(device, build_set_target(3, Mode.CURRENT, 0.02))[0] == 0
    assert _call(device, build_set_mode(4, Mode.CURRENT))[0] == 0
    status = decode_status(_call(device, build_get_status(5))[1])
    assert status.mode == int(Mode.CURRENT)
    assert status.state == 2
    assert status.iq == pytest.approx(0.02, rel=1e-6)
    assert status.iq_ref == pytest.approx(0.02, rel=1e-6)
    assert _call(device, build_set_param(6, 0x0010, 0.1))[0] == int(Result.EPERM)
    # In RUN, SET_TARGET kind must match the current mode.
    assert _call(device, build_set_target(7, Mode.SPEED, 1.0))[0] == int(
        Result.EINVAL
    )
    assert _call(device, build_set_target(8, Mode.CURRENT, 0.03))[0] == 0
    status = decode_status(_call(device, build_get_status(9))[1])
    assert status.iq_ref == pytest.approx(0.03, rel=1e-6)
    # Switching RUN -> RUN is rejected until STOP.
    assert _call(device, build_set_mode(10, Mode.SPEED))[0] == int(Result.EPERM)
    assert _call(device, build_set_mode(11, Mode.OPENLOOP))[0] == int(
        Result.ENOTSUP
    )
    assert _call(device, build_set_mode(12, Mode.STOP))[0] == 0
    status = decode_status(_call(device, build_get_status(13))[1])
    assert status.mode == 0
    assert status.state == 0
    assert status.iq_ref == 0.0
    # STOP clears target validity: a new RUN needs a fresh SET_TARGET.
    assert _call(device, build_set_mode(14, Mode.CURRENT))[0] == int(Result.EPERM)

    assert _call(device, build_set_target(15, Mode.CURRENT, 0.02))[0] == 0
    assert _call(device, build_set_mode(16, Mode.CURRENT))[0] == 0
    # Keepalive within 500 ms keeps RUN.
    assert device.tick(300) == b""
    assert _call(device, build_ping(17))[0] == 0
    assert device.tick(300) == b""
    status = decode_status(_call(device, build_get_status(18))[1])
    assert status.mode == int(Mode.CURRENT)
    # No request for >500 ms -> firmware stops and zeroes target validity.
    assert device.tick(600) == b""
    status = decode_status(_call(device, build_get_status(19))[1])
    assert status.mode == 0
    assert status.state == 0
    assert status.iq_ref == 0.0
    assert _call(device, build_set_mode(20, Mode.CURRENT))[0] == int(Result.EPERM)


def test_binary_telemetry_and_budget() -> None:
    device = FakeMotorDevice()
    assert _call(device, build_set_telemetry(1, 50, 0xFFFF))[0] == 0
    raw = device.tick(100)
    frames = _frames_from(raw)
    assert len(frames) == 5
    for index, frame in enumerate(frames):
        assert frame.flags == int(Flags.EVENT)
        assert frame.msg_id == int(MsgId.TELEMETRY_EVENT)
        assert frame.seq == index
        telemetry = decode_live_telemetry(frame.payload)
        assert telemetry.tick_ms == 100
        assert telemetry.mask == 0xFFFF
        assert telemetry.channel_ids == tuple(range(16))
        assert telemetry.values[11] == pytest.approx(11.66, abs=1e-5)
        assert telemetry.values[15] == 0.0
    # 16ch@500Hz = 500 * (20 + 64) = 42 kB/s > 35 kB/s -> rejected, old config kept.
    assert _call(device, build_set_telemetry(2, 500, 0xFFFF))[0] == int(
        Result.ERANGE
    )
    assert len(_frames_from(device.tick(20))) == 1
    # 8ch@500Hz = 26 kB/s is allowed.
    assert _call(device, build_set_telemetry(3, 500, 0x00FF))[0] == 0
    masked = decode_live_telemetry(
        _frames_from(device.tick(10))[0].payload
    )
    assert masked.channel_ids == tuple(range(8))
    assert _call(device, build_set_telemetry(4, 0, 0))[0] == 0
    assert device.tick(100) == b""


def test_justfloat_output_and_response_suppression() -> None:
    device = FakeMotorDevice()
    assert _call(device, build_set_telemetry(1, 50, 0xFFFF, 1))[0] == 0
    raw = device.tick(100)
    assert len(raw) == 5 * 68
    frames = JustFloatParser().feed(raw)
    assert len(frames) == 5
    assert frames[0][11] == pytest.approx(11.66, abs=1e-5)
    assert frames[0][13] == pytest.approx(21.0, abs=1e-5)
    assert frames[0][15] == 0.0

    # While JustFloat is active, commands execute but binary responses are muted.
    assert device.receive(build_set_target(2, Mode.CURRENT, 0.02).encode()) == b""
    assert device.receive(build_set_mode(3, Mode.CURRENT).encode()) == b""
    assert device.receive(build_ping(4).encode()) == b""
    assert device.mode == int(Mode.CURRENT)
    frames = JustFloatParser().feed(device.tick(20))
    assert frames[0][15] == pytest.approx(34.0)

    # Invalid telemetry under an active stream stays muted and keeps old config.
    assert device.receive(b"") == b""
    validation_payload = build_set_telemetry(5, 50, 0xFFFF, 2).encode()
    assert device.receive(validation_payload) == b""

    # Closing (or switching to binary) returns a binary ACK.
    closing = device.receive(build_set_telemetry(6, 0, 0, 0).encode())
    frames = _frames_from(closing)
    assert len(frames) == 1
    assert struct.unpack_from("<h", frames[0].payload, 0)[0] == 0
    assert device.receive(build_set_telemetry(7, 50, 0xFFFF, 1).encode()) != b""
    # 4-byte legacy disable is also acknowledged while JustFloat is active.
    assert len(_frames_from(device.receive(build_set_telemetry(8, 0, 0).encode()))) == 1
    status = decode_status(_call(device, build_get_status(9))[1])
    assert status.mode == int(Mode.CURRENT)
    assert status.state == 2
    with pytest.raises(ProtocolError):
        decode_justfloat_frame(b"\x00" * 68)


def test_fault_latch_clear_and_calibration() -> None:
    device = FakeMotorDevice()
    assert _call(device, build_calib_save(1))[0] == int(Result.ENOTSUP)
    device.inject_fault(int(Fault.OVERCURRENT))
    status = decode_status(_call(device, build_get_status(2))[1])
    assert status.mode == 0
    assert status.state == 5
    assert status.faults == int(Fault.OVERCURRENT)
    assert _call(device, build_set_mode(3, Mode.CURRENT))[0] == int(Result.EPERM)
    assert _call(device, build_set_target(4, Mode.CURRENT, 0.02))[0] == int(
        Result.EPERM
    )
    device.fault_clear_safe = False
    assert _call(device, build_clear_fault(5))[0] == int(Result.EBUSY)
    device.fault_clear_safe = True
    assert _call(device, build_clear_fault(6))[0] == 0
    status = decode_status(_call(device, build_get_status(7))[1])
    assert status.faults == 0
    assert status.state == 0
    assert _call(device, build_clear_fault(8))[0] == 0

    savable = FakeMotorDevice(save_calib=True)
    assert decode_info(_call(savable, build_get_info(1))[1]).capabilities & 0x08
    assert _call(savable, build_calib_save(2))[0] == 0
    assert _call(savable, build_set_target(3, Mode.CURRENT, 0.02))[0] == 0
    assert _call(savable, build_set_mode(4, Mode.CURRENT))[0] == 0
    assert _call(savable, build_calib_save(5))[0] == int(Result.EPERM)


def test_trace_immediate_capture_and_validation() -> None:
    device = FakeMotorDevice()
    result, data = _call(device, build_trace_status(1))
    assert result == 0
    trace = decode_trace_status(data)
    assert trace.state == int(TraceState.IDLE)
    assert trace.capacity_points == 1024
    assert trace.sample_rate_hz == 20000
    assert trace.captured_samples == 0
    assert trace.trigger_index == 0xFFFFFFFF
    assert _call(device, build_trace_read(2, 0, 10))[0] == int(Result.EBUSY)

    assert _call(device, build_trace_arm(3, 0x01FF, 4, 8))[0] == int(Result.EINVAL)
    assert _call(device, build_trace_arm(4, 0x0801, 4, 0))[0] == int(Result.EINVAL)
    assert _call(device, build_trace_arm(5, 0x0801, 1000, 25))[0] == int(
        Result.ERANGE
    )
    assert _call(
        device,
        build_trace_arm(6, 0x0802, 4, 8, trigger_channel=0, trigger_edge=1, trigger_level=0.0),
    )[0] == int(Result.EINVAL)
    result, _ = _call(
        device,
        build_trace_arm(7, 0x0801, 4, 8, trigger_channel=0xFF),
    )
    assert result == 0
    assert _call(
        device, build_trace_arm(8, 0x0801, 4, 8, trigger_channel=0xFF)
    )[0] == int(Result.EBUSY)

    device.tick(1)  # 20 samples, enough for 4 pre + 8 post
    trace = decode_trace_status(_call(device, build_trace_status(9))[1])
    assert trace.state == int(TraceState.DONE)
    assert trace.captured_samples == 12
    assert trace.trigger_index == 4
    assert trace.channel_mask == 0x0801
    assert trace.channel_count == 2
    assert trace.trigger_tick_ms == 1
    assert trace.dropped_samples == 0

    result, data = _call(device, build_trace_read(10, 0, 100))
    assert result == 0
    chunk = decode_trace_read(data)
    assert chunk.start_sample == 0
    assert chunk.samples == 12
    assert chunk.channels == 2
    assert len(chunk.rows()) == 12
    assert chunk.rows()[0][1] == pytest.approx(11.66, abs=1e-5)
    result, data = _call(device, build_trace_read(11, 9, 100))
    assert result == 0
    tail = decode_trace_read(data)
    assert tail.start_sample == 9
    assert tail.samples == 3
    assert _call(device, build_trace_read(12, 12, 10))[0] == int(Result.ERANGE)
    assert _call(device, build_trace_read(13, 0, 0))[0] == int(Result.EINVAL)

    assert _call(device, build_trace_abort(14))[0] == 0
    trace = decode_trace_status(_call(device, build_trace_status(15))[1])
    assert trace.state == int(TraceState.IDLE)
    assert trace.captured_samples == 0
    assert trace.trigger_index == 0xFFFFFFFF


def test_trace_edge_trigger_stop_to_current_and_chunked_read() -> None:
    device = FakeMotorDevice()
    assert _call(device, build_set_target(1, Mode.CURRENT, 0.02))[0] == 0
    assert _call(device, build_set_mode(2, Mode.CURRENT))[0] == 0
    assert _call(
        device,
        build_trace_arm(3, 0x8030, 100, 400, trigger_channel=15, trigger_edge=1, trigger_level=1.0),
    )[0] == int(Result.EBUSY)
    assert _call(device, build_set_mode(4, Mode.STOP))[0] == 0

    mask = (1 << 4) | (1 << 5) | (1 << 11) | (1 << 15)
    result, _ = _call(
        device,
        build_trace_arm(
            5,
            mask,
            100,
            400,
            trigger_channel=15,
            trigger_edge=1,
            trigger_level=1.0,
        ),
    )
    assert result == 0
    assert device.tick(5) == b""
    trace = decode_trace_status(_call(device, build_trace_status(6))[1])
    assert trace.state == int(TraceState.ARMED)
    assert trace.captured_samples == 0
    assert trace.trigger_index == 0xFFFFFFFF

    assert _call(device, build_set_target(7, Mode.CURRENT, 0.03))[0] == 0
    assert _call(device, build_set_mode(8, Mode.CURRENT))[0] == 0
    assert device.tick(20) == b""
    trace = decode_trace_status(_call(device, build_trace_status(9))[1])
    assert trace.state == int(TraceState.DONE)
    assert trace.captured_samples == 500
    assert trace.trigger_index == 100
    assert trace.channel_count == 4
    assert trace.channel_mask == mask
    assert trace.trigger_tick_ms == 25

    rows: list[tuple[float, ...]] = []
    start = 0
    seq = 10
    while start < 500:
        result, data = _call(device, build_trace_read(seq, start, 1000))
        assert result == 0
        chunk = decode_trace_read(data)
        assert chunk.start_sample == start
        assert chunk.channels == 4
        assert chunk.samples <= 15  # 61 // 4
        chunk_rows = chunk.rows()
        assert len(chunk_rows) == chunk.samples
        rows.extend(chunk_rows)
        start += chunk.samples
        seq += 1
    assert len(rows) == 500
    assert all(row[3] == 0.0 for row in rows[:100])
    assert all(row[3] == pytest.approx(34.0) for row in rows[100:])
    assert all(row[1] == pytest.approx(0.03, rel=1e-5) for row in rows[100:])
