"""Stateful M25 runtime link service used by the REST/WebSocket API."""

from __future__ import annotations

import math
import struct
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from ..protocol import (
    CHANNEL_MASK_ALL,
    PARAM_SPECS,
    PROTOCOL_VERSION,
    Calib,
    Flags,
    Frame,
    FrameParser,
    Info,
    LiveTelemetry,
    Mode,
    MsgId,
    ProtocolError,
    Result,
    Status,
    decode_calib,
    decode_info,
    decode_live_telemetry,
    decode_param_value,
    decode_status,
    encode_param_value,
    split_response,
)
from ..protocol.channels import telemetry_error
from ..protocol.params import validate_param_value
from ..transport.base import PortBusyError, PortOpenError, Transport
from .converters import (
    calib_to_dict,
    info_to_dict,
    param_to_dict,
    status_to_dict,
    telemetry_frame_to_dict,
)
from .errors import MotorError

MSG_NAMES = {int(item): item.name for item in MsgId}
MODE_BY_NAME = {
    "STOP": int(Mode.STOP),
    "OPENLOOP": int(Mode.OPENLOOP),
    "CURRENT": int(Mode.CURRENT),
    "SPEED": int(Mode.SPEED),
    "POSITION": int(Mode.POSITION),
}
RUN_MODES = (int(Mode.CURRENT), int(Mode.SPEED), int(Mode.POSITION))
WIRE_MESSAGES = {
    int(Result.EPERM): "operation not allowed in current state",
    int(Result.ENOENT): "item not found",
    int(Result.EIO): "device I/O error",
    int(Result.ENOMEM): "insufficient memory",
    int(Result.EBUSY): "device busy or conditions still unsafe",
    int(Result.ENODEV): "device not ready",
    int(Result.EINVAL): "invalid argument",
    int(Result.ERANGE): "value out of range or not finite",
    int(Result.ENOTSUP): "not supported or not enabled in firmware",
}


def _parse_mode(value: int | str) -> int:
    if isinstance(value, bool):
        raise MotorError(Result.EINVAL, "invalid mode")
    if isinstance(value, str):
        text = value.strip().upper()
        if text in MODE_BY_NAME:
            return MODE_BY_NAME[text]
        if text.isdigit():
            value = int(text)
        else:
            raise MotorError(Result.EINVAL, f"invalid mode: {value}")
    if isinstance(value, int) and value in MODE_BY_NAME.values():
        return value
    raise MotorError(Result.EINVAL, f"invalid mode: {value}")


def _finite_number(value: object, name: str = "value") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MotorError(Result.ERANGE, f"{name} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise MotorError(Result.ERANGE, f"{name} must be finite")
    return number


@dataclass
class _Pending:
    event: threading.Event
    frame: Frame
    sent_at: float
    result: tuple[int, bytes] | None = None
    error: str | None = None
    error_code: int | None = None


class MotorService:
    """Owns the exclusive serial link, background reader, keepalive and logs."""

    def __init__(
        self,
        *,
        transport_factory: Callable[[str, int], Transport],
        ports_provider: Callable[[], list[dict[str, str]]],
        transport_mode: str = "serial",
        on_event: Callable[[dict[str, Any]], None] | None = None,
        keepalive_interval_s: float = 0.1,
        read_timeout_s: float = 0.02,
        log_capacity: int = 500,
    ) -> None:
        self._transport_factory = transport_factory
        self._ports_provider = ports_provider
        self._transport_mode = transport_mode
        self._on_event = on_event or (lambda event: None)
        self._keepalive_interval_s = keepalive_interval_s
        self._read_timeout_s = read_timeout_s

        self._lock = threading.RLock()
        self._transport: Transport | None = None
        self._worker: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._connected = False
        self._port: str | None = None
        self._baudrate = 460800
        self._connected_at = 0.0
        self._last_error: str | None = None

        self._info: Info | None = None
        self._status: Status | None = None
        self._calib: Calib | None = None
        self._telemetry_config: dict[str, Any] = {
            "rate_hz": 0,
            "mask": CHANNEL_MASK_ALL,
            "format": 0,
        }

        self._seq = 1
        self._pending: dict[int, _Pending] = {}
        self._control_pending: dict[int, float] = {}
        self._last_tx_at = 0.0

        self._logs: deque[dict[str, Any]] = deque(maxlen=log_capacity)
        self._log_id = 0
        self._stats: dict[str, Any] = {
            "requests_tx": 0,
            "error_count": 0,
            "ack_count": 0,
            "ack_last_ms": 0.0,
            "ack_max_ms": 0.0,
            "telemetry_frames_rx": 0,
            "telemetry_last_tick_ms": 0,
        }

    # ------------------------------------------------------------------ public

    @property
    def transport_mode(self) -> str:
        return self._transport_mode

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    def set_event_sink(self, callback: Callable[[dict[str, Any]], None]) -> None:
        self._on_event = callback

    def list_ports(self) -> list[dict[str, str]]:
        try:
            return list(self._ports_provider())
        except Exception:
            return []

    def connection(self) -> dict[str, Any]:
        with self._lock:
            return self._connection_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "connection": self._connection_locked(),
                "info": info_to_dict(self._info) if self._info else None,
                "status": status_to_dict(self._status) if self._status else None,
                "calib": calib_to_dict(self._calib) if self._calib else None,
                "telemetry": dict(self._telemetry_config),
                "diagnostics": self._diagnostics_locked(),
            }

    def connect(self, port: str, baudrate: int = 460800) -> dict[str, Any]:
        with self._lock:
            if (
                self._connected
                or self._worker is not None
                or self._transport is not None
            ):
                raise MotorError(Result.EBUSY, "already connected")
            self._last_error = None
        try:
            transport = self._transport_factory(port, int(baudrate))
            transport.open()
        except PortBusyError as exc:
            self._last_error = str(exc)
            raise MotorError(Result.EBUSY, str(exc)) from exc
        except PortOpenError as exc:
            self._last_error = str(exc)
            raise MotorError(Result.ENODEV, str(exc)) from exc
        except Exception as exc:
            self._last_error = str(exc)
            raise MotorError(Result.ENODEV, f"open {port} failed: {exc}") from exc

        with self._lock:
            self._transport = transport
            self._port = port
            self._baudrate = int(baudrate)
            self._connected = True
            self._connected_at = time.monotonic()
            self._last_tx_at = 0.0
            self._stop_event = threading.Event()
            self._pending.clear()
            self._control_pending.clear()
            self._info = None
            self._status = None
            self._calib = None
            self._telemetry_config = {
                "rate_hz": 0,
                "mask": CHANNEL_MASK_ALL,
                "format": 0,
            }
            self._stats = {
                "requests_tx": 0,
                "error_count": 0,
                "ack_count": 0,
                "ack_last_ms": 0.0,
                "ack_max_ms": 0.0,
                "telemetry_frames_rx": 0,
                "telemetry_last_tick_ms": 0,
            }
            worker = threading.Thread(
                target=self._worker_loop,
                name="omni-motor-link",
                daemon=True,
            )
            self._worker = worker
            worker.start()

        try:
            self._fetch_info()
            self._refresh_status()
            self._fetch_calib()
        except Exception as exc:
            self._close_link(str(exc))
            raise
        connection = self.connection()
        self._emit({"type": "connection", "connection": connection})
        return self.snapshot()

    def disconnect(self) -> None:
        with self._lock:
            connected = self._connected
        if connected:
            try:
                self._request_ok(
                    int(MsgId.SET_MODE),
                    bytes([int(Mode.STOP)]),
                    timeout=0.35,
                )
            except Exception:
                pass
        self._close_link(None)

    def shutdown(self) -> None:
        self.disconnect()

    def get_info(self) -> Info:
        self._require_connected()
        with self._lock:
            info = self._info
        if info is None:
            info = self._fetch_info()
        return info

    def get_status(self) -> Status:
        self._require_connected()
        return self._refresh_status()

    def get_calibration(self) -> Calib:
        self._require_connected()
        return self._fetch_calib()

    def set_target(self, kind: int | str, value: float) -> Status:
        self._require_connected()
        self._check_protocol()
        mode = _parse_mode(kind)
        if mode not in RUN_MODES:
            raise MotorError(Result.EINVAL, "target kind must be CURRENT/SPEED/POSITION")
        target = _finite_number(value, "target")
        self._request_ok(
            int(MsgId.SET_TARGET),
            struct.pack("<B3xf", mode, target),
        )
        return self._refresh_status()

    def set_mode(self, mode: int | str) -> Status:
        self._require_connected()
        self._check_protocol()
        mode_value = _parse_mode(mode)
        self._request_ok(
            int(MsgId.SET_MODE),
            bytes([mode_value]),
        )
        return self._refresh_status()

    def stop(self) -> Status:
        return self.set_mode(Mode.STOP)

    def enable(self, mode: int | str, target: float) -> Status:
        """Set target then enter RUN (single UI action, firmware gates still apply)."""

        self._require_connected()
        self._check_protocol()
        mode_value = _parse_mode(mode)
        if mode_value not in RUN_MODES:
            raise MotorError(Result.EINVAL, "enable mode must be CURRENT/SPEED/POSITION")
        target_value = _finite_number(target, "target")
        self._request_ok(
            int(MsgId.SET_TARGET),
            struct.pack("<B3xf", mode_value, target_value),
        )
        self._request_ok(
            int(MsgId.SET_MODE),
            bytes([mode_value]),
        )
        return self._refresh_status()

    def get_param(self, param_id: int) -> float | int:
        self._require_connected()
        spec = PARAM_SPECS.get(param_id)
        if spec is None:
            raise MotorError(Result.ENOENT, f"unknown parameter 0x{param_id:04X}")
        data = self._request_ok(
            int(MsgId.GET_PARAM),
            struct.pack("<H", param_id),
        )
        try:
            return decode_param_value(param_id, data)
        except ProtocolError as exc:
            raise MotorError(Result.EIO, f"invalid parameter payload: {exc}") from exc

    def get_all_params(self) -> list[dict[str, Any]]:
        self._require_connected()
        result: list[dict[str, Any]] = []
        for spec in PARAM_SPECS.values():
            value = self.get_param(spec.param_id)
            result.append(param_to_dict(spec, value))
        return result

    def get_param_info(self, param_id: int) -> dict[str, Any]:
        spec = PARAM_SPECS.get(param_id)
        if spec is None:
            raise MotorError(Result.ENOENT, f"unknown parameter 0x{param_id:04X}")
        value = self.get_param(param_id)
        return param_to_dict(spec, value)

    def set_param(self, param_id: int, value: float | int) -> float | int:
        self._require_connected()
        self._check_protocol()
        spec = PARAM_SPECS.get(param_id)
        if spec is None:
            raise MotorError(Result.ENOENT, f"unknown parameter 0x{param_id:04X}")
        if spec.read_only:
            raise MotorError(Result.EPERM, f"parameter {spec.name} is read-only")
        try:
            validate_param_value(param_id, value)
            raw = encode_param_value(param_id, value)
        except ProtocolError as exc:
            raise MotorError(Result.ERANGE, str(exc)) from exc
        self._request_ok(
            int(MsgId.SET_PARAM),
            struct.pack("<H", param_id) + raw,
        )
        return decode_param_value(param_id, raw)

    def apply_params(
        self, changes: Sequence[tuple[int, float | int]]
    ) -> dict[str, Any]:
        self._require_connected()
        results: list[dict[str, Any]] = []
        for param_id, value in changes:
            try:
                applied = self.set_param(param_id, value)
            except MotorError as exc:
                results.append(
                    {
                        "id": param_id,
                        "ok": False,
                        "error": exc.to_dict(),
                    }
                )
                return {"ok": False, "results": results}
            results.append({"id": param_id, "ok": True, "value": applied})
        return {"ok": True, "results": results}

    def calibration_save(self) -> None:
        self._require_connected()
        self._check_protocol()
        self._request_ok(int(MsgId.CALIB_SAVE))

    def clear_fault(self) -> Status:
        self._require_connected()
        self._check_protocol()
        self._request_ok(int(MsgId.CLEAR_FAULT))
        return self._refresh_status()

    def set_telemetry(
        self,
        rate_hz: int,
        mask: int = CHANNEL_MASK_ALL,
        *,
        format: int = 0,
    ) -> dict[str, Any]:
        self._require_connected()
        self._check_protocol()
        if isinstance(rate_hz, bool) or not isinstance(rate_hz, int):
            raise MotorError(Result.EINVAL, "rate_hz must be an integer")
        if isinstance(mask, bool) or not isinstance(mask, int):
            raise MotorError(Result.EINVAL, "mask must be an integer")
        if isinstance(format, bool) or not isinstance(format, int):
            raise MotorError(Result.EINVAL, "format must be an integer")
        if format != 0:
            raise MotorError(
                Result.ENOTSUP,
                "OMNI Motor backend streams binary telemetry only",
            )
        error = telemetry_error(rate_hz, mask, format)
        if error is not None:
            raise MotorError(error, "invalid telemetry rate/mask budget")
        payload = struct.pack("<HH", rate_hz, mask)
        self._request_ok(int(MsgId.SET_TELEMETRY), payload)
        with self._lock:
            self._telemetry_config = {
                "rate_hz": rate_hz,
                "mask": mask,
                "format": format,
            }
            config = dict(self._telemetry_config)
        self._emit({"type": "telemetry_config", "telemetry": config})
        return config

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            return self._diagnostics_locked()

    def get_logs(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            count = max(1, min(int(limit), 500))
            return [dict(entry) for entry in list(self._logs)[-count:]]

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()

    # --------------------------------------------------------------- internals

    def _connection_locked(self) -> dict[str, Any]:
        return {
            "connected": self._connected,
            "port": self._port,
            "baudrate": self._baudrate,
            "mode": self._transport_mode,
            "protocol_version": PROTOCOL_VERSION,
            "error": self._last_error,
        }

    def _diagnostics_locked(self) -> dict[str, Any]:
        uptime_ms = (
            int((time.monotonic() - self._connected_at) * 1000)
            if self._connected
            else 0
        )
        return {
            "connected": self._connected,
            "port": self._port,
            "baudrate": self._baudrate,
            "mode": self._transport_mode,
            "last_error": self._last_error,
            "uptime_ms": uptime_ms,
            "telemetry": dict(self._telemetry_config),
            **self._stats,
        }

    def _emit(self, event: dict[str, Any]) -> None:
        try:
            self._on_event(event)
        except Exception:
            pass

    def _emit_status(self, status: Status) -> None:
        self._emit(
            {
                "type": "status",
                "status": status_to_dict(status),
                "timestamp_ms": int(time.time() * 1000),
            }
        )

    def _require_connected(self) -> None:
        with self._lock:
            if not self._connected or self._transport is None:
                raise MotorError(Result.ENODEV, "motor link is not connected")

    def _check_protocol(self) -> None:
        with self._lock:
            info = self._info
        if info is not None and info.proto_major != PROTOCOL_VERSION:
            raise MotorError(
                Result.ENOTSUP,
                f"unsupported protocol major {info.proto_major}",
            )

    def _alloc_seq_locked(self) -> int:
        seq = self._seq
        self._seq = 1 if self._seq >= 0xFFFF else self._seq + 1
        return seq

    def _transmit(self, frame: Frame) -> None:
        with self._lock:
            if not self._connected or self._transport is None:
                raise MotorError(Result.ENODEV, "motor link is not connected")
            transport = self._transport
            self._last_tx_at = time.monotonic()
            self._stats["requests_tx"] += 1
        try:
            transport.write(frame.encode())
        except Exception as exc:
            error = str(exc)
            self._mark_link_lost(error)
            raise MotorError(Result.EIO, error) from exc
        self._log_frame("TX", frame)

    def _request_raw(
        self,
        msg_id: int,
        payload: bytes = b"",
        *,
        timeout: float = 0.75,
    ) -> tuple[int, bytes]:
        with self._lock:
            if not self._connected or self._transport is None:
                raise MotorError(Result.ENODEV, "motor link is not connected")
            seq = self._alloc_seq_locked()
        frame = Frame(
            flags=int(Flags.REQUEST),
            seq=seq,
            msg_id=int(msg_id),
            payload=payload,
        )
        pending = _Pending(
            event=threading.Event(),
            frame=frame,
            sent_at=time.monotonic(),
        )
        with self._lock:
            self._pending[seq] = pending
        try:
            self._transmit(frame)
        except Exception:
            with self._lock:
                self._pending.pop(seq, None)
            raise
        if not pending.event.wait(timeout):
            with self._lock:
                self._pending.pop(seq, None)
                self._stats["error_count"] += 1
            raise MotorError(
                Result.EIO,
                f"request timeout: {MSG_NAMES.get(int(msg_id), hex(int(msg_id)))}",
            )
        if pending.error is not None:
            raise MotorError(
                pending.error_code or int(Result.EIO),
                pending.error,
            )
        assert pending.result is not None
        return pending.result

    def _request_ok(
        self,
        msg_id: int,
        payload: bytes = b"",
        *,
        timeout: float = 0.75,
    ) -> bytes:
        result, data = self._request_raw(msg_id, payload, timeout=timeout)
        if result < 0:
            name = MSG_NAMES.get(int(msg_id), hex(int(msg_id)))
            message = WIRE_MESSAGES.get(result, f"device error {result}")
            raise MotorError(result, f"{name}: {message}")
        return data

    def _fetch_info(self) -> Info:
        data = self._request_ok(int(MsgId.GET_INFO))
        try:
            info = decode_info(data)
        except ProtocolError as exc:
            raise MotorError(Result.EIO, f"invalid info payload: {exc}") from exc
        with self._lock:
            self._info = info
        return info

    def _fetch_calib(self) -> Calib:
        data = self._request_ok(int(MsgId.CALIB_GET))
        try:
            calib = decode_calib(data)
        except ProtocolError as exc:
            raise MotorError(Result.EIO, f"invalid calib payload: {exc}") from exc
        with self._lock:
            self._calib = calib
        return calib

    def _refresh_status(self) -> Status:
        self._check_protocol()
        self._request_ok(int(MsgId.GET_STATUS))
        with self._lock:
            status = self._status
        if status is None:
            raise MotorError(Result.EIO, "status response missing")
        return status

    def _close_link(self, error: str | None) -> None:
        with self._lock:
            was_active = self._connected or self._transport is not None
            if not was_active:
                return
            self._connected = False
            self._last_error = error
            self._stop_event.set()
            transport = self._transport
            self._transport = None
            worker = self._worker
            self._worker = None
            pending = list(self._pending.values())
            self._pending.clear()
            self._control_pending.clear()
            for item in pending:
                item.error = error or "connection closed"
                item.error_code = int(Result.ENODEV)
                item.event.set()
            self._telemetry_config = {
                "rate_hz": 0,
                "mask": CHANNEL_MASK_ALL,
                "format": 0,
            }
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=1.0)
        self._emit({"type": "connection", "connection": self.connection()})

    def _mark_link_lost(self, error: str) -> None:
        self._close_link(error)

    def _worker_loop(self) -> None:
        parser = FrameParser()
        stop_event = self._stop_event
        while not stop_event.is_set():
            try:
                self._keepalive_if_due()
            except Exception as exc:
                if stop_event.is_set():
                    break
                self._mark_link_lost(f"keepalive failed: {exc}")
                break
            transport = self._transport
            if transport is None:
                break
            try:
                chunk = transport.read(self._read_timeout_s)
            except Exception as exc:
                if stop_event.is_set():
                    break
                self._mark_link_lost(f"read failed: {exc}")
                break
            if not chunk:
                continue
            for frame in parser.feed(chunk):
                try:
                    self._handle_incoming(frame)
                except Exception:
                    continue

    def _keepalive_if_due(self) -> None:
        now = time.monotonic()
        with self._lock:
            if not self._connected or self._transport is None:
                return
            status = self._status
            if status is None or status.mode == 0 or status.faults != 0:
                return
            if now - self._last_tx_at < self._keepalive_interval_s:
                return
            seq = self._alloc_seq_locked()
            frame = Frame(
                flags=int(Flags.REQUEST),
                seq=seq,
                msg_id=int(MsgId.GET_STATUS),
                payload=b"",
            )
            self._control_pending[seq] = now
        try:
            self._transmit(frame)
        except MotorError:
            return

    def _handle_incoming(self, frame: Frame) -> None:
        now = time.monotonic()
        if frame.flags == int(Flags.RESPONSE):
            try:
                result, data = split_response(frame.payload)
            except ProtocolError:
                return
            pending: _Pending | None = None
            latency_ms: float | None = None
            with self._lock:
                pending = self._pending.pop(frame.seq, None)
                control_sent = self._control_pending.pop(frame.seq, None)
                if result != 0:
                    self._stats["error_count"] += 1
                if pending is not None:
                    latency_ms = (now - pending.sent_at) * 1000.0
                elif control_sent is not None:
                    latency_ms = (now - control_sent) * 1000.0
                if latency_ms is not None:
                    self._stats["ack_count"] += 1
                    self._stats["ack_last_ms"] = round(latency_ms, 3)
                    self._stats["ack_max_ms"] = round(
                        max(float(self._stats["ack_max_ms"]), latency_ms),
                        3,
                    )
            self._log_frame("RX", frame, result=result)
            status_obj: Status | None = None
            if (
                result == 0
                and frame.msg_id == int(MsgId.GET_STATUS)
            ):
                try:
                    status_obj = decode_status(data)
                except ProtocolError:
                    status_obj = None
                if status_obj is not None:
                    with self._lock:
                        if self._connected:
                            self._status = status_obj
            if pending is not None:
                pending.result = (result, data)
                pending.event.set()
            if status_obj is not None:
                self._emit_status(status_obj)
        elif frame.flags == int(Flags.EVENT):
            if frame.msg_id == int(MsgId.TELEMETRY_EVENT):
                try:
                    telemetry: LiveTelemetry = decode_live_telemetry(frame.payload)
                except ProtocolError:
                    return
                with self._lock:
                    self._stats["telemetry_frames_rx"] += 1
                    self._stats["telemetry_last_tick_ms"] = telemetry.tick_ms
                self._emit(
                    {
                        "type": "telemetry",
                        "frame": telemetry_frame_to_dict(telemetry),
                    }
                )
            else:
                self._log_frame("RX", frame)

    def _log_frame(
        self,
        direction: str,
        frame: Frame,
        *,
        result: int | None = None,
    ) -> None:
        if int(frame.msg_id) == int(MsgId.TELEMETRY_EVENT):
            return
        entry: dict[str, Any]
        with self._lock:
            self._log_id += 1
            msg_name = MSG_NAMES.get(
                int(frame.msg_id), f"0x{int(frame.msg_id):04X}"
            )
            entry = {
                "id": self._log_id,
                "ts_ms": int(time.time() * 1000),
                "direction": direction,
                "msg_id": int(frame.msg_id),
                "msg_name": msg_name,
                "seq": frame.seq,
                "payload_len": len(frame.payload),
                "result": result,
                "hex": frame.encode().hex(),
            }
            self._logs.append(entry)
        self._emit({"type": "log", "entry": entry})
