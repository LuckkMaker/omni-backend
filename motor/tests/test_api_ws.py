"""End-to-end test of server.py (FAKE transport), REST API and WebSocket."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest
from websockets.sync.client import connect as ws_connect

BACKEND_DIR = pathlib.Path(__file__).resolve().parents[1]


class _Server:
    def __init__(self, proc: subprocess.Popen[str], base_url: str, port: int) -> None:
        self.proc = proc
        self.base_url = base_url
        self.port = port

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
    ) -> tuple[int, dict]:
        data = None
        headers: dict[str, str] = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8")
            return exc.code, json.loads(payload) if payload else {}


@pytest.fixture
def server(tmp_path: pathlib.Path) -> Iterator[_Server]:
    env = os.environ.copy()
    env["OMNI_MOTOR_TRANSPORT"] = "fake"
    env["OMNI_MOTOR_STATE_DIR"] = str(tmp_path / "state")
    env["OMNI_COM_LEASE_DIR"] = str(tmp_path / "com")
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-B", "server.py", "--port", "0"],
        cwd=str(BACKEND_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        first = proc.stdout.readline() if proc.stdout else ""
        if not first.strip():
            stderr = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"backend failed to start: {stderr}")
        info = json.loads(first)
        port = int(info["port"])
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 10.0
        health: dict = {}
        status = 0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(base + "/api/health", timeout=1) as r:
                    status = r.status
                    health = json.loads(r.read().decode("utf-8"))
                if status == 200 and health.get("ok"):
                    break
            except Exception:
                time.sleep(0.05)
        else:
            raise RuntimeError("backend health check timeout")
        yield _Server(proc, base, port)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)


def test_rest_control_params_and_errors(server: _Server) -> None:
    status, health = server.request("GET", "/api/health")
    assert status == 200
    assert health["ok"] is True
    assert health["status"] == "ok"
    assert health["service"] == "motor"
    assert health["protocol"] == 1
    assert isinstance(health["pid"], int)
    assert health["transport_mode"] == "fake"
    assert health["connected"] is False

    status, ports = server.request("GET", "/api/ports")
    assert status == 200
    assert ports["mode"] == "fake"
    assert ports["ports"][0]["device"] == "FAKE"

    status, channels = server.request("GET", "/api/channels")
    assert status == 200
    assert len(channels["channels"]) == 16
    assert channels["channels"][11]["name"] == "vbus_v"

    status, snap = server.request(
        "POST",
        "/api/connection/connect",
        {"port": "FAKE", "baudrate": 460800},
    )
    assert status == 200
    assert snap["connection"]["connected"] is True
    assert snap["info"]["proto_major"] == 1
    assert snap["info"]["capabilities"] == 0x37
    assert snap["status"]["mode"] == 0
    assert snap["calib"]["valid"] == 1

    status, info = server.request("GET", "/api/info")
    assert status == 200
    assert info["info"]["fw_version"] == "foc_irdt-0.1"
    status, state = server.request("GET", "/api/status")
    assert status == 200
    assert state["status"]["mode_name"] == "STOP"

    status, params = server.request("GET", "/api/params")
    assert status == 200
    assert len(params["params"]) == 22

    status, applied = server.request(
        "POST",
        "/api/params/apply",
        {
            "changes": [
                {"id": 0x0010, "value": 0.1},
                {"id": 0x0011, "value": 1.5},
            ]
        },
    )
    assert status == 200
    assert applied["ok"] is True
    assert [item["ok"] for item in applied["results"]] == [True, True]
    status, param = server.request("GET", "/api/params/16")
    assert status == 200
    assert param["param"]["value"] == pytest.approx(0.1, rel=1e-6)
    status, watchdog = server.request(
        "PUT", "/api/params/54", {"value": 400}
    )
    assert status == 200
    assert watchdog["param"]["name"] == "WATCHDOG_MS"
    assert watchdog["param"]["value"] == 400

    status, read_only = server.request(
        "PUT", "/api/params/1", {"value": 8.0}
    )
    assert status == 409
    assert read_only["error"]["code"] == -1
    assert read_only["error"]["name"] == "EPERM"
    status, out_of_range = server.request(
        "PUT", "/api/params/19", {"value": 0.5}
    )
    assert status == 400
    assert out_of_range["error"]["code"] == -34

    status, failed_apply = server.request(
        "POST",
        "/api/params/apply",
        {
            "changes": [
                {"id": 0x0012, "value": 40.0},
                {"id": 0x0013, "value": 0.9},
            ]
        },
    )
    assert status == 200
    assert failed_apply["ok"] is False
    assert failed_apply["results"][0]["ok"] is True
    assert failed_apply["results"][1]["error"]["code"] == -34

    status, enabled = server.request(
        "POST",
        "/api/control/enable",
        {"mode": "CURRENT", "target": 0.02},
    )
    assert status == 200
    assert enabled["status"]["mode_name"] == "CURRENT"
    assert enabled["status"]["state_name"] == "RUN_CURRENT"
    assert enabled["status"]["iq_ref"] == pytest.approx(0.02, rel=1e-6)

    status, target = server.request(
        "POST",
        "/api/control/target",
        {"kind": "CURRENT", "value": 0.03},
    )
    assert status == 200
    assert target["status"]["iq_ref"] == pytest.approx(0.03, rel=1e-6)

    status, wrong_mode = server.request(
        "POST", "/api/control/mode", {"mode": "SPEED"}
    )
    assert status == 409
    assert wrong_mode["error"]["code"] == -1
    status, wrong_target = server.request(
        "POST",
        "/api/control/target",
        {"kind": "SPEED", "value": 1.0},
    )
    assert status == 400
    assert wrong_target["error"]["code"] == -22

    status, unsupported = server.request("POST", "/api/calibration/save")
    assert status == 501
    assert unsupported["error"]["code"] == -95
    status, stopped = server.request("POST", "/api/control/stop")
    assert status == 200
    assert stopped["status"]["mode"] == 0
    assert stopped["status"]["iq_ref"] == 0.0

    status, logs = server.request("GET", "/api/logs?limit=100")
    assert status == 200
    assert any(
        entry["direction"] == "RX" and entry["msg_name"] == "SET_MODE"
        for entry in logs["entries"]
    )
    assert all(
        entry["msg_name"] != "TELEMETRY_EVENT" for entry in logs["entries"]
    )
    status, cleared = server.request("DELETE", "/api/logs")
    assert status == 200
    assert cleared["ok"] is True
    status, logs_after = server.request("GET", "/api/logs")
    assert status == 200
    assert logs_after["entries"] == []

    status, diag = server.request("GET", "/api/diagnostics")
    assert status == 200
    assert diag["connected"] is True
    assert diag["requests_tx"] > 0
    assert diag["ack_count"] > 0
    assert diag["encoder_trigger_errors"] == 0


def test_websocket_snapshot_and_telemetry_batch(server: _Server) -> None:
    status, _ = server.request(
        "POST", "/api/connection/connect", {"port": "FAKE"}
    )
    assert status == 200
    with ws_connect(
        f"ws://127.0.0.1:{server.port}/ws",
        open_timeout=5,
        close_timeout=1,
    ) as ws:
        snapshot = json.loads(ws.recv(timeout=3))
        assert snapshot["type"] == "snapshot"
        assert snapshot["data"]["connection"]["connected"] is True
        assert snapshot["data"]["info"]["board"] == "irdt_v1.3"
        assert snapshot["data"]["status"]["mode"] == 0

        status, config = server.request(
            "POST",
            "/api/telemetry/config",
            {"rate_hz": 50, "mask": 0xFFFF},
        )
        assert status == 200
        assert config["telemetry"]["rate_hz"] == 50

        frames: list[dict] = []
        deadline = time.time() + 2.0
        while time.time() < deadline and not frames:
            message = json.loads(ws.recv(timeout=2))
            if message.get("type") == "telemetry_batch":
                frames.extend(message["frames"])
        assert frames
        for frame in frames:
            assert frame["mask"] == 0xFFFF
            assert len(frame["values"]) == 16
            assert frame["values"][11] == pytest.approx(11.66, abs=1e-5)

        status, disabled = server.request(
            "POST", "/api/telemetry/config", {"rate_hz": 0, "mask": 0}
        )
        assert status == 200
        assert disabled["telemetry"]["rate_hz"] == 0

    status, budget = server.request(
        "POST",
        "/api/telemetry/config",
        {"rate_hz": 500, "mask": 0xFFFF},
    )
    assert status == 400
    assert budget["error"]["code"] == -34

    status, _ = server.request("POST", "/api/control/stop")
    assert status == 200
    status, snap = server.request("POST", "/api/connection/disconnect")
    assert status == 200
    assert snap["connection"]["connected"] is False
    status, error = server.request("GET", "/api/status")
    assert status == 503
    assert error["error"]["code"] == -19
