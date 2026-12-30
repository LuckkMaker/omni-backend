"""FastAPI REST/WebSocket app for OMNI Motor."""

from __future__ import annotations

import asyncio
import os
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel

try:
    from common import omni_service
except ImportError:  # direct motor/tests imports put only motor/ on sys.path
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from common import omni_service

from .. import __version__
from ..protocol import PARAM_SPECS, ProtocolError
from ..transport import (
    FakeMotorTransport,
    SerialTransport,
    list_fake_ports,
    list_serial_ports,
)
from .converters import (
    calib_to_dict,
    channels_to_dict,
    info_to_dict,
    param_to_dict,
    status_to_dict,
)
from .errors import MotorError
from .events import EventHub
from .service import MotorService

SERVICE_NAME = "motor"
PROTOCOL_VERSION = 1


class ConnectRequest(BaseModel):
    port: str
    baudrate: int = 460800


class TargetRequest(BaseModel):
    kind: int | str
    value: float


class ModeRequest(BaseModel):
    mode: int | str


class EnableRequest(BaseModel):
    mode: int | str
    target: float


class TelemetryRequest(BaseModel):
    rate_hz: int
    mask: int = 0xFFFF


class ParamValueRequest(BaseModel):
    value: int | float


class ParamChangeRequest(BaseModel):
    id: int
    value: int | float


class ParamApplyRequest(BaseModel):
    changes: list[ParamChangeRequest]


def build_default_service() -> MotorService:
    mode = os.environ.get("OMNI_MOTOR_TRANSPORT", "serial").strip().lower()
    if mode == "fake":
        return MotorService(
            transport_factory=lambda _port, _baud: FakeMotorTransport(),
            ports_provider=list_fake_ports,
            transport_mode="fake",
        )
    return MotorService(
        transport_factory=lambda port, baud: SerialTransport(port, baud),
        ports_provider=list_serial_ports,
        transport_mode="serial",
    )


def create_app(
    service: MotorService | None = None,
    hub: EventHub | None = None,
) -> FastAPI:
    hub = hub or EventHub()
    service = service or build_default_service()
    service.set_event_sink(hub.publish)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        hub.start(asyncio.get_running_loop())
        try:
            yield
        finally:
            await asyncio.to_thread(service.shutdown)
            hub.stop()

    app = FastAPI(
        title="OMNI Motor Backend",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.service = service
    app.state.hub = hub
    omni_service.install_shutdown(app, SERVICE_NAME)

    @app.exception_handler(MotorError)
    async def motor_error_handler(_request: Any, exc: MotorError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": exc.to_dict()},
        )

    @app.exception_handler(ProtocolError)
    async def protocol_error_handler(
        _request: Any, exc: ProtocolError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": -22,
                    "name": "EINVAL",
                    "message": str(exc),
                }
            },
        )

    # ------------------------------------------------------------- health/meta

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return omni_service.health_payload(
            SERVICE_NAME,
            __version__,
            PROTOCOL_VERSION,
            ok=True,
            time_ms=int(time.time() * 1000),
            connected=service.connected,
            transport_mode=service.transport_mode,
        )

    @app.get("/api/ports")
    def ports() -> dict[str, Any]:
        return {
            "mode": service.transport_mode,
            "ports": service.list_ports(),
        }

    @app.get("/api/channels")
    def channels() -> dict[str, Any]:
        return {"channels": channels_to_dict()}

    @app.get("/api/snapshot")
    def snapshot() -> dict[str, Any]:
        return service.snapshot()

    @app.get("/api/connection")
    def connection() -> dict[str, Any]:
        return service.snapshot()

    @app.post("/api/connection/connect")
    def connect(body: ConnectRequest) -> dict[str, Any]:
        return service.connect(body.port, body.baudrate)

    @app.post("/api/connection/disconnect")
    def disconnect() -> dict[str, Any]:
        service.disconnect()
        return service.snapshot()

    @app.get("/api/info")
    def info() -> dict[str, Any]:
        return {"info": info_to_dict(service.get_info())}

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        return {"status": status_to_dict(service.get_status())}

    @app.get("/api/calibration")
    def calibration() -> dict[str, Any]:
        return {"calib": calib_to_dict(service.get_calibration())}

    @app.post("/api/calibration/save")
    def calibration_save() -> dict[str, Any]:
        service.calibration_save()
        return {"ok": True}

    # ----------------------------------------------------------------- control

    @app.post("/api/control/target")
    def control_target(body: TargetRequest) -> dict[str, Any]:
        state = service.set_target(body.kind, body.value)
        return {"ok": True, "status": status_to_dict(state)}

    @app.post("/api/control/mode")
    def control_mode(body: ModeRequest) -> dict[str, Any]:
        state = service.set_mode(body.mode)
        return {"ok": True, "status": status_to_dict(state)}

    @app.post("/api/control/stop")
    def control_stop() -> dict[str, Any]:
        state = service.stop()
        return {"ok": True, "status": status_to_dict(state)}

    @app.post("/api/control/enable")
    def control_enable(body: EnableRequest) -> dict[str, Any]:
        state = service.enable(body.mode, body.target)
        return {"ok": True, "status": status_to_dict(state)}

    # ------------------------------------------------------------------ params

    @app.get("/api/params")
    def params() -> dict[str, Any]:
        return {"params": service.get_all_params()}

    @app.post("/api/params/apply")
    def params_apply(body: ParamApplyRequest) -> dict[str, Any]:
        changes = [(item.id, item.value) for item in body.changes]
        return service.apply_params(changes)

    @app.get("/api/params/{param_id}")
    def param_get(param_id: int) -> dict[str, Any]:
        return {"param": service.get_param_info(param_id)}

    @app.put("/api/params/{param_id}")
    def param_set(param_id: int, body: ParamValueRequest) -> dict[str, Any]:
        value = service.set_param(param_id, body.value)
        spec = PARAM_SPECS[param_id]
        return {"ok": True, "param": param_to_dict(spec, value)}

    # ----------------------------------------------------------------- telemetry

    @app.post("/api/telemetry/config")
    def telemetry_config(body: TelemetryRequest) -> dict[str, Any]:
        config = service.set_telemetry(body.rate_hz, body.mask)
        return {"ok": True, "telemetry": config}

    @app.post("/api/faults/clear")
    def fault_clear() -> dict[str, Any]:
        state = service.clear_fault()
        return {"ok": True, "status": status_to_dict(state)}

    # -------------------------------------------------------- diagnostics/logs

    @app.get("/api/diagnostics")
    def diagnostics() -> dict[str, Any]:
        data = service.diagnostics()
        data["encoder_trigger_errors"] = None
        if service.connected:
            try:
                data["encoder_trigger_errors"] = service.get_param(0x0040)
            except MotorError:
                pass
        return data

    @app.get("/api/logs")
    def logs(limit: int = Query(default=200, ge=1, le=500)) -> dict[str, Any]:
        return {"entries": service.get_logs(limit)}

    @app.delete("/api/logs")
    def logs_clear() -> dict[str, Any]:
        service.clear_logs()
        return {"ok": True}

    # ---------------------------------------------------------------- websocket

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        subscriber = await hub.subscribe()
        try:
            await websocket.send_json(
                {"type": "snapshot", "data": service.snapshot()}
            )

            async def sender() -> None:
                while True:
                    event = await subscriber.get()
                    await websocket.send_json(event)

            async def receiver() -> None:
                while True:
                    await websocket.receive_text()

            send_task = asyncio.create_task(sender())
            recv_task = asyncio.create_task(receiver())
            done, pending = await asyncio.wait(
                {send_task, recv_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            for task in pending:
                try:
                    await task
                except (asyncio.CancelledError, WebSocketDisconnect):
                    pass
                except Exception:
                    pass
            for task in done:
                try:
                    task.result()
                except (WebSocketDisconnect, asyncio.CancelledError):
                    pass
                except Exception:
                    pass
        except WebSocketDisconnect:
            pass
        finally:
            await hub.unsubscribe(subscriber)
            try:
                await websocket.close()
            except Exception:
                pass

    return app


app = create_app()
