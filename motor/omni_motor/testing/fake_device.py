"""Deterministic in-memory M25 runtime device used by protocol/backend tests."""

from __future__ import annotations

import math
import struct

from ..protocol.channels import (
    encode_justfloat_frame,
    encode_live_telemetry,
    justfloat_slots,
    telemetry_error,
)
from ..protocol.constants import (
    CHANNEL_MASK_ALL,
    TRACE_MAX_CHANNELS,
    TRACE_MAX_PAYLOAD_SAMPLES,
    TRACE_NOMINAL_RATE_HZ,
    TRACE_SAMPLE_PERIOD_MS,
    Capability,
    Flags,
    Mode,
    MsgId,
    Result,
    RunState,
    TraceState,
)
from ..protocol.frame import Frame, FrameParser, ProtocolError
from ..protocol.messages import (
    Calib,
    Info,
    Status,
    TraceArm,
    TraceStatus,
    encode_trace_read,
    pack_result,
)
from ..protocol.params import (
    PARAM_SPECS,
    ParamType,
    check_vbus_pair,
    encode_param_value,
    validate_param_value,
)
TWO_PI = 2.0 * math.pi


def _wrap_2pi(angle: float) -> float:
    return angle % TWO_PI


def _wrap_pi(angle: float) -> float:
    return (angle + math.pi) % TWO_PI - math.pi


def _clamp(value: float, limit: float) -> float:
    return max(-limit, min(limit, value))


class FakeMotorDevice:
    """Stateful protocol simulator with the same wire semantics as the contract."""

    def __init__(
        self,
        *,
        save_calib: bool = False,
        trace_enabled: bool = True,
        capabilities: int | None = None,
        fw_version: str = "foc_irdt-0.1",
        board: str = "irdt_v1.3",
        motor: str = "d2208",
        link_timeout_ms: int = 500,
        trace_points: int = 1024,
    ) -> None:
        self.parser = FrameParser()
        self.now_ms = 0
        self._event_seq = 0

        self.save_calib_enabled = save_calib
        self.trace_enabled = trace_enabled
        if capabilities is None:
            caps = (
                Capability.CURRENT
                | Capability.SPEED
                | Capability.POSITION
                | Capability.LIVE_TELEMETRY
            )
            if save_calib:
                caps |= Capability.SAVE_CALIB
            if trace_enabled:
                caps |= Capability.TRACE
            capabilities = int(caps)
        self.info = Info(
            proto_major=1,
            proto_minor=0,
            axis_count=1,
            max_payload=256,
            fw_version=fw_version,
            board=board,
            motor=motor,
            capabilities=capabilities,
        )

        self.params: dict[int, float | int] = {
            param_id: spec.default for param_id, spec in PARAM_SPECS.items()
        }
        self.calib = Calib(
            valid=1,
            direction=-1,
            angle_offset_rad=1.017,
            current_offset=(2069, 1962, 2094),
        )
        self.calibrated = 1
        self.faults = 0
        self.fault_clear_safe = True
        self.mode = int(Mode.STOP)
        self.target_valid = False
        self.target_kind: int | None = None
        self.target_value = 0.0

        self.position_rad = 0.0
        self.speed_rad_s = 0.0
        self.iq = 0.0
        self.id = 0.0
        self.iq_ref = 0.0
        self.pos_ref_rad = 0.0
        self.spd_ref_rad_s = 0.0
        self.vbus_v = 11.66
        self.motor_c = 0.0
        self.driver_c = 21.0
        self.theta_elec = 0.0
        self.vd = 0.0
        self.vq = 0.0

        self.link_timeout_ms = link_timeout_ms
        self.last_request_ms = 0

        self.telemetry_rate_hz = 0
        self.telemetry_mask = CHANNEL_MASK_ALL
        self.telemetry_format = 0
        self._telemetry_accum_ms = 0.0

        self.trace_capacity = trace_points
        self._reset_trace()
        self._trace_accum_ms = 0.0
        self._trace_counter = 0
        self._trace_pre_buf: list[tuple[float, ...]] = []
        self._trace_record: list[tuple[float, ...]] = []
        self._trace_prev_trigger: float | None = None
        self._trace_trigger_tick_ms = 0

    # ------------------------------------------------------------------ public

    def feed(self, data: bytes) -> bytes:
        """Alias for receive() for byte-stream transports."""

        return self.receive(data)

    def receive(self, data: bytes) -> bytes:
        """Parse bytes, execute request frames, return response bytes."""

        out = bytearray()
        for frame in self.parser.feed(data):
            response = self._handle_frame(frame)
            if response is not None:
                out.extend(response.encode())
        return bytes(out)

    def tick(self, dt_ms: int) -> bytes:
        """Advance simulated time, apply link timeout, emit due telemetry."""

        if isinstance(dt_ms, bool) or not isinstance(dt_ms, (int, float)) or dt_ms < 0:
            raise ValueError("dt_ms must be a non-negative number")
        self.now_ms += int(dt_ms)
        self._check_link_timeout()
        self._simulate(float(dt_ms))
        self._trace_tick(float(dt_ms))
        return self._collect_telemetry(float(dt_ms))

    def inject_fault(self, mask: int) -> None:
        """Simulate a latched protection fault (stops and zeroes vector)."""

        self.faults |= int(mask)
        self.mode = int(Mode.STOP)
        self.target_valid = False
        self.iq_ref = 0.0
        self.iq = 0.0
        self.id = 0.0
        self.speed_rad_s = 0.0

    def state(self) -> int:
        return self._effective_state()

    # ----------------------------------------------------------------- helpers

    def _effective_state(self) -> int:
        if self.faults:
            return int(RunState.FAULT)
        if self.mode == int(Mode.STOP):
            return int(RunState.STOP)
        if self.mode == int(Mode.CURRENT):
            return int(RunState.RUN_CURRENT)
        if self.mode == int(Mode.SPEED):
            return int(RunState.RUN_SPEED)
        if self.mode == int(Mode.POSITION):
            return int(RunState.RUN_POSITION)
        return int(RunState.STOP)

    def _justfloat_active(self) -> bool:
        return self.telemetry_rate_hz > 0 and self.telemetry_format == 1

    def _check_link_timeout(self) -> None:
        if (
            self.mode != int(Mode.STOP)
            and self.faults == 0
            and self.now_ms - self.last_request_ms > self.link_timeout_ms
        ):
            self.mode = int(Mode.STOP)
            self.target_valid = False
            self.target_kind = None
            self.iq_ref = 0.0
            self.iq = 0.0
            self.speed_rad_s = 0.0
            self.spd_ref_rad_s = 0.0

    def _status(self) -> Status:
        return Status(
            mode=self.mode,
            state=self._effective_state(),
            calibrated=self.calibrated,
            faults=self.faults,
            position_rad=self.position_rad,
            speed_rad_s=self.speed_rad_s,
            iq=self.iq,
            id=self.id,
            iq_ref=self.iq_ref,
            pos_ref_rad=self.pos_ref_rad,
            spd_ref_rad_s=self.spd_ref_rad_s,
            vbus_v=self.vbus_v,
            motor_c=self.motor_c,
            driver_c=self.driver_c,
            theta_elec=self.theta_elec,
            vd=self.vd,
            vq=self.vq,
        )

    def _simulate(self, dt_ms: float) -> None:
        if self.faults:
            self.iq = 0.0
            self.id = 0.0
            self.iq_ref = 0.0
            self.speed_rad_s = 0.0
            return
        dt_s = dt_ms / 1000.0
        if self.mode == int(Mode.CURRENT):
            self.iq_ref = self.target_value if self.target_valid else 0.0
            self.iq = self.iq_ref
            self.id = 0.0
        elif self.mode == int(Mode.SPEED):
            self.spd_ref_rad_s = self.target_value if self.target_valid else 0.0
            alpha = min(1.0, dt_s * 4.0)
            self.speed_rad_s += (
                self.spd_ref_rad_s - self.speed_rad_s
            ) * alpha
            limit = float(self.params[0x0014])
            self.iq_ref = _clamp(
                (self.spd_ref_rad_s - self.speed_rad_s) * 0.075, limit
            )
            self.iq = self.iq_ref
            self.id = 0.0
            self.position_rad = _wrap_2pi(
                self.position_rad + self.speed_rad_s * dt_s
            )
        elif self.mode == int(Mode.POSITION):
            self.pos_ref_rad = _wrap_2pi(self.target_value)
            err = _wrap_pi(self.pos_ref_rad - self.position_rad)
            speed_limit = float(self.params[0x0024])
            cmd_speed = _clamp(err * 0.8, speed_limit)
            alpha = min(1.0, dt_s * 5.0)
            self.speed_rad_s += (cmd_speed - self.speed_rad_s) * alpha
            limit = float(self.params[0x0013])
            self.spd_ref_rad_s = cmd_speed
            self.iq_ref = _clamp(
                (cmd_speed - self.speed_rad_s) * 0.01, limit
            )
            self.iq = self.iq_ref
            self.id = 0.0
            self.position_rad = _wrap_2pi(
                self.position_rad + self.speed_rad_s * dt_s
            )
        else:
            self.iq_ref = 0.0
            self.iq = 0.0
            self.id = 0.0
            self.speed_rad_s = 0.0
            self.spd_ref_rad_s = 0.0
        pole_pairs = float(self.params[0x0001])
        self.theta_elec = _wrap_2pi(self.position_rad * pole_pairs)

    def _channel_values(self) -> tuple[float, ...]:
        amp = self.iq
        theta = self.theta_elec
        ia = amp * math.cos(theta)
        ib = amp * math.cos(theta - TWO_PI / 3.0)
        ic = amp * math.cos(theta + TWO_PI / 3.0)
        return (
            ia,
            ib,
            ic,
            self.id,
            self.iq,
            self.iq_ref,
            self.theta_elec,
            self.position_rad,
            self.speed_rad_s,
            self.pos_ref_rad,
            self.spd_ref_rad_s,
            self.vbus_v,
            self.motor_c,
            self.driver_c,
            float(self.faults),
            float(self.mode + 16 * self._effective_state()),
        )

    def _collect_telemetry(self, dt_ms: float) -> bytes:
        if self.telemetry_rate_hz <= 0:
            self._telemetry_accum_ms = 0.0
            return b""
        period_ms = 1000.0 / self.telemetry_rate_hz
        self._telemetry_accum_ms += dt_ms
        out = bytearray()
        values = dict(enumerate(self._channel_values()))
        while self._telemetry_accum_ms + 1e-9 >= period_ms:
            self._telemetry_accum_ms -= period_ms
            if self.telemetry_format == 1:
                slots = justfloat_slots(values, self.telemetry_mask)
                out.extend(encode_justfloat_frame(slots))
            else:
                payload = encode_live_telemetry(
                    self.now_ms, self.telemetry_mask, values
                )
                frame = Frame(
                    flags=int(Flags.EVENT),
                    seq=self._event_seq,
                    msg_id=int(MsgId.TELEMETRY_EVENT),
                    payload=payload,
                )
                self._event_seq = (self._event_seq + 1) & 0xFFFF
                out.extend(frame.encode())
        return bytes(out)

    # -------------------------------------------------------------- trace----

    def _reset_trace(self) -> None:
        self.trace_state = int(TraceState.IDLE)
        self.trace_channel_mask = 0
        self.trace_channel_ids: tuple[int, ...] = ()
        self.trace_pre = 0
        self.trace_post = 0
        self.trace_trigger_channel = 0xFF
        self.trace_trigger_edge = 1
        self.trace_trigger_level = 0.0

    def _trace_status(self) -> TraceStatus:
        done = self.trace_state == int(TraceState.DONE)
        triggered = self.trace_state in (
            int(TraceState.CAPTURING),
            int(TraceState.DONE),
        )
        return TraceStatus(
            state=self.trace_state,
            trigger_channel=self.trace_trigger_channel,
            trigger_edge=self.trace_trigger_edge,
            channel_count=len(self.trace_channel_ids),
            pre_samples=self.trace_pre,
            post_samples=self.trace_post,
            channel_mask=self.trace_channel_mask,
            captured_samples=len(self._trace_record) if done else 0,
            trigger_index=self.trace_pre
            if triggered
            else 0xFFFFFFFF,
            trigger_tick_ms=self._trace_trigger_tick_ms
            if triggered
            else 0,
            dropped_samples=0,
            capacity_points=self.trace_capacity,
            sample_rate_hz=TRACE_NOMINAL_RATE_HZ,
        )

    def _trace_sample_values(self) -> tuple[float, ...]:
        self._trace_counter += 1
        values = list(self._channel_values())
        running = self.faults == 0 and self.mode != int(Mode.STOP)
        ripple = 0.001 * math.sin(self._trace_counter * 0.1) if running else 0.0
        iq_meas = self.iq + ripple
        theta = self.theta_elec + (
            self._trace_counter % 200
        ) * 0.01
        amp = iq_meas
        values[0] = amp * math.cos(theta)
        values[1] = amp * math.cos(theta - TWO_PI / 3.0)
        values[2] = amp * math.cos(theta + TWO_PI / 3.0)
        values[4] = iq_meas
        values[6] = _wrap_2pi(theta)
        return tuple(values)

    def _trace_tick(self, dt_ms: float) -> None:
        if self.trace_state not in (
            int(TraceState.ARMED),
            int(TraceState.CAPTURING),
        ):
            return
        self._trace_accum_ms += dt_ms
        period = TRACE_SAMPLE_PERIOD_MS
        while self._trace_accum_ms + 1e-9 >= period and self.trace_state in (
            int(TraceState.ARMED),
            int(TraceState.CAPTURING),
        ):
            self._trace_accum_ms -= period
            self._trace_process_sample()

    def _trace_process_sample(self) -> None:
        sample = self._trace_sample_values()
        trigger_value = sample[
            self.trace_trigger_channel
            if self.trace_trigger_channel != 0xFF
            else 15
        ]
        if self.trace_state == int(TraceState.ARMED):
            if len(self._trace_pre_buf) < self.trace_pre:
                self._trace_pre_buf.append(sample)
                self._trace_prev_trigger = trigger_value
                return
            triggered = False
            if self.trace_trigger_channel == 0xFF:
                triggered = True
            elif self._trace_prev_trigger is not None:
                prev = self._trace_prev_trigger
                level = self.trace_trigger_level
                if self.trace_trigger_edge == 1:
                    triggered = prev < level <= trigger_value
                else:
                    triggered = prev > level >= trigger_value
            self._trace_prev_trigger = trigger_value
            if not triggered:
                if self.trace_pre > 0:
                    self._trace_pre_buf.pop(0)
                    self._trace_pre_buf.append(sample)
                return
            self.trace_state = int(TraceState.CAPTURING)
            self._trace_trigger_tick_ms = self.now_ms
            self._trace_record = list(self._trace_pre_buf) + [sample]
            if len(self._trace_record) >= self.trace_pre + self.trace_post:
                self._trace_record = self._trace_record[
                    : self.trace_pre + self.trace_post
                ]
                self.trace_state = int(TraceState.DONE)
        elif self.trace_state == int(TraceState.CAPTURING):
            self._trace_record.append(sample)
            if len(self._trace_record) >= self.trace_pre + self.trace_post:
                self._trace_record = self._trace_record[
                    : self.trace_pre + self.trace_post
                ]
                self.trace_state = int(TraceState.DONE)

    # -------------------------------------------------------------- request--

    def _handle_frame(self, frame: Frame) -> Frame | None:
        if frame.flags != int(Flags.REQUEST) or frame.version != 1:
            return None
        was_justfloat = self._justfloat_active()
        self.last_request_ms = self.now_ms
        try:
            result, data = self._dispatch(frame.msg_id, frame.payload)
        except _CommandError as exc:
            result, data = exc.result, b""
        except (ProtocolError, struct.error, ValueError):
            result, data = int(Result.EINVAL), b""
        justfloat_after = self._justfloat_active()
        if was_justfloat and not (
            frame.msg_id == int(MsgId.SET_TELEMETRY) and not justfloat_after
        ):
            return None
        return Frame(
            flags=int(Flags.RESPONSE),
            seq=frame.seq,
            msg_id=frame.msg_id,
            payload=pack_result(result, data),
        )

    def _dispatch(self, msg_id: int, payload: bytes) -> tuple[int, bytes]:
        if msg_id == int(MsgId.PING):
            self._expect_len(payload, 0)
            return int(Result.OK), struct.pack("<I", self.now_ms & 0xFFFFFFFF)
        if msg_id == int(MsgId.GET_INFO):
            self._expect_len(payload, 0)
            return int(Result.OK), self.info.encode()
        if msg_id == int(MsgId.GET_STATUS):
            self._expect_len(payload, 0)
            return int(Result.OK), self._status().encode()
        if msg_id == int(MsgId.SET_MODE):
            return self._set_mode(payload)
        if msg_id == int(MsgId.SET_TARGET):
            return self._set_target(payload)
        if msg_id == int(MsgId.GET_PARAM):
            return self._get_param(payload)
        if msg_id == int(MsgId.SET_PARAM):
            return self._set_param(payload)
        if msg_id == int(MsgId.CLEAR_FAULT):
            return self._clear_fault(payload)
        if msg_id == int(MsgId.CALIB_GET):
            self._expect_len(payload, 0)
            return int(Result.OK), self.calib.encode()
        if msg_id == int(MsgId.CALIB_SAVE):
            return self._calib_save(payload)
        if msg_id == int(MsgId.SET_TELEMETRY):
            return self._set_telemetry(payload)
        if msg_id == int(MsgId.TRACE_ARM):
            return self._trace_arm(payload)
        if msg_id == int(MsgId.TRACE_READ):
            return self._trace_read(payload)
        if msg_id == int(MsgId.TRACE_ABORT):
            self._expect_len(payload, 0)
            self._reset_trace()
            self._trace_pre_buf = []
            self._trace_record = []
            self._trace_prev_trigger = None
            self._trace_trigger_tick_ms = 0
            self._trace_accum_ms = 0.0
            self._trace_counter = 0
            return int(Result.OK), b""
        if msg_id == int(MsgId.TRACE_STATUS):
            self._expect_len(payload, 0)
            return int(Result.OK), self._trace_status().encode()
        return int(Result.ENOTSUP), b""

    @staticmethod
    def _expect_len(payload: bytes, length: int) -> None:
        if len(payload) != length:
            raise _CommandError(Result.EINVAL)

    def _set_mode(self, payload: bytes) -> tuple[int, bytes]:
        self._expect_len(payload, 1)
        mode = payload[0]
        if mode == int(Mode.STOP):
            self.mode = int(Mode.STOP)
            self.target_valid = False
            self.iq_ref = 0.0
            self.iq = 0.0
            self.speed_rad_s = 0.0
            self.spd_ref_rad_s = 0.0
            return int(Result.OK), b""
        if mode == int(Mode.OPENLOOP):
            return int(Result.ENOTSUP), b""
        if mode not in (
            int(Mode.CURRENT),
            int(Mode.SPEED),
            int(Mode.POSITION),
        ):
            return int(Result.EINVAL), b""
        if self.faults:
            return int(Result.EPERM), b""
        if self.mode != int(Mode.STOP):
            return int(Result.EPERM), b""
        if not self.calibrated or not self.target_valid or self.target_kind != mode:
            return int(Result.EPERM), b""
        cap = {
            int(Mode.CURRENT): int(Capability.CURRENT),
            int(Mode.SPEED): int(Capability.SPEED),
            int(Mode.POSITION): int(Capability.POSITION),
        }[mode]
        if not self.info.capabilities & cap:
            return int(Result.ENOTSUP), b""
        self.mode = mode
        if mode == int(Mode.CURRENT):
            self.iq_ref = self.target_value
            self.iq = self.target_value
        elif mode == int(Mode.SPEED):
            self.spd_ref_rad_s = self.target_value
        else:
            self.pos_ref_rad = _wrap_2pi(self.target_value)
        return int(Result.OK), b""

    def _set_target(self, payload: bytes) -> tuple[int, bytes]:
        self._expect_len(payload, 8)
        kind = payload[0]
        (value,) = struct.unpack_from("<f", payload, 4)
        if not math.isfinite(value):
            return int(Result.ERANGE), b""
        if kind not in (
            int(Mode.CURRENT),
            int(Mode.SPEED),
            int(Mode.POSITION),
        ):
            return int(Result.EINVAL), b""
        if self.faults:
            return int(Result.EPERM), b""
        if self.mode != int(Mode.STOP) and self.mode != kind:
            return int(Result.EINVAL), b""
        if kind == int(Mode.CURRENT):
            current_limit = float(self.params[0x0013])
            if abs(value) > current_limit:
                return int(Result.ERANGE), b""
        elif kind == int(Mode.SPEED):
            max_rps = float(self.params[0x0035]) * TWO_PI / 60.0
            if abs(value) > max_rps:
                return int(Result.ERANGE), b""
        else:
            value = _wrap_2pi(value)
        self.target_valid = True
        self.target_kind = kind
        self.target_value = value
        if self.mode == kind:
            if kind == int(Mode.CURRENT):
                self.iq_ref = value
            elif kind == int(Mode.SPEED):
                self.spd_ref_rad_s = value
            else:
                self.pos_ref_rad = value
        return int(Result.OK), b""

    def _get_param(self, payload: bytes) -> tuple[int, bytes]:
        self._expect_len(payload, 2)
        (param_id,) = struct.unpack("<H", payload)
        spec = PARAM_SPECS.get(param_id)
        if spec is None:
            return int(Result.ENOENT), b""
        return int(Result.OK), encode_param_value(param_id, self.params[param_id])

    def _set_param(self, payload: bytes) -> tuple[int, bytes]:
        self._expect_len(payload, 6)
        (param_id,) = struct.unpack_from("<H", payload, 0)
        spec = PARAM_SPECS.get(param_id)
        if spec is None:
            return int(Result.ENOENT), b""
        if spec.read_only:
            return int(Result.EPERM), b""
        if self.faults or self.mode != int(Mode.STOP):
            return int(Result.EPERM), b""
        raw = payload[2:6]
        if spec.kind is ParamType.F32:
            (value,) = struct.unpack("<f", raw)
        else:
            (value,) = struct.unpack("<I", raw)
        try:
            validate_param_value(param_id, value)
        except ProtocolError:
            return int(Result.ERANGE), b""
        if param_id in (0x0030, 0x0031) and not check_vbus_pair(
            param_id, value, self.params
        ):
            return int(Result.ERANGE), b""
        self.params[param_id] = value
        return int(Result.OK), b""

    def _clear_fault(self, payload: bytes) -> tuple[int, bytes]:
        self._expect_len(payload, 0)
        if self.faults == 0:
            return int(Result.OK), b""
        if not self.fault_clear_safe:
            return int(Result.EBUSY), b""
        self.faults = 0
        self.mode = int(Mode.STOP)
        self.target_valid = False
        self.target_kind = None
        self.iq_ref = 0.0
        self.iq = 0.0
        self.speed_rad_s = 0.0
        self.spd_ref_rad_s = 0.0
        return int(Result.OK), b""

    def _calib_save(self, payload: bytes) -> tuple[int, bytes]:
        self._expect_len(payload, 0)
        if not (
            self.save_calib_enabled
            and self.info.capabilities & int(Capability.SAVE_CALIB)
        ):
            return int(Result.ENOTSUP), b""
        if self.faults or self.mode != int(Mode.STOP):
            return int(Result.EPERM), b""
        if not self.calib.valid:
            return int(Result.EPERM), b""
        return int(Result.OK), b""

    def _set_telemetry(self, payload: bytes) -> tuple[int, bytes]:
        if len(payload) not in (4, 5):
            raise _CommandError(Result.EINVAL)
        rate_hz, mask = struct.unpack_from("<HH", payload, 0)
        fmt = payload[4] if len(payload) == 5 else 0
        err = telemetry_error(rate_hz, mask, fmt)
        if err is not None:
            return int(err), b""
        self.telemetry_rate_hz = rate_hz
        self.telemetry_mask = mask
        self.telemetry_format = fmt
        self._telemetry_accum_ms = 0.0
        return int(Result.OK), b""

    def _trace_arm(self, payload: bytes) -> tuple[int, bytes]:
        self._expect_len(payload, 16)
        if (
            self.trace_state != int(TraceState.IDLE)
            or self.mode != int(Mode.STOP)
            or self.faults
        ):
            return int(Result.EBUSY), b""
        arm = TraceArm.decode(payload)
        mask = arm.channel_mask
        if mask == 0 or mask & ~0xFFFF or mask.bit_count() > TRACE_MAX_CHANNELS:
            return int(Result.EINVAL), b""
        if arm.post_samples < 1:
            return int(Result.EINVAL), b""
        if arm.pre_samples + arm.post_samples > self.trace_capacity:
            return int(Result.ERANGE), b""
        if arm.trigger_channel != 0xFF and (
            arm.trigger_channel > 15 or not (mask & (1 << arm.trigger_channel))
        ):
            return int(Result.EINVAL), b""
        if arm.trigger_edge not in (0, 1):
            return int(Result.EINVAL), b""
        if not math.isfinite(arm.trigger_level):
            return int(Result.ERANGE), b""
        self.trace_state = int(TraceState.ARMED)
        self.trace_channel_mask = mask
        self.trace_channel_ids = tuple(
            ch for ch in range(16) if mask & (1 << ch)
        )
        self.trace_pre = arm.pre_samples
        self.trace_post = arm.post_samples
        self.trace_trigger_channel = arm.trigger_channel
        self.trace_trigger_edge = arm.trigger_edge
        self.trace_trigger_level = arm.trigger_level
        self._trace_pre_buf = []
        self._trace_record = []
        self._trace_prev_trigger = None
        self._trace_trigger_tick_ms = 0
        self._trace_accum_ms = 0.0
        self._trace_counter = 0
        return int(Result.OK), b""

    def _trace_read(self, payload: bytes) -> tuple[int, bytes]:
        self._expect_len(payload, 4)
        start_sample, max_samples = struct.unpack("<HH", payload)
        if max_samples == 0:
            return int(Result.EINVAL), b""
        if self.trace_state != int(TraceState.DONE):
            return int(Result.EBUSY), b""
        channels = self.trace_channel_ids
        if start_sample >= len(self._trace_record):
            return int(Result.ERANGE), b""
        channel_count = len(channels)
        max_by_payload = max(1, TRACE_MAX_PAYLOAD_SAMPLES // channel_count)
        samples = min(
            max_samples,
            len(self._trace_record) - start_sample,
            max_by_payload,
        )
        rows = self._trace_record[start_sample : start_sample + samples]
        flat: list[float] = []
        for row in rows:
            flat.extend(row[ch] for ch in channels)
        return int(Result.OK), encode_trace_read(start_sample, channel_count, flat)


class _CommandError(Exception):
    def __init__(self, result: Result) -> None:
        self.result = int(result)
