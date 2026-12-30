#!/usr/bin/env python3
"""OMNI ESP service entrypoint (stdout first line: {"port": N})."""

from __future__ import annotations

import argparse
import atexit
import json
import os
import socket
import sys
from pathlib import Path

_ESP_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _ESP_DIR.parent
for _path in (_ESP_DIR, _REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api import esp, system
from common import omni_service
from core.jtag_backend import jtag_backend

SERVICE_NAME = "esp"
BACKEND_VERSION = "0.5.0"
PROTOCOL_VERSION = 1

app = FastAPI(title="OMNI ESP Backend", version=BACKEND_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(esp.router, prefix="/api", tags=["esp"])
app.include_router(system.router, prefix="/api", tags=["system"])
omni_service.install_shutdown(app, SERVICE_NAME)
atexit.register(jtag_backend.shutdown)


@app.get("/api/health")
async def health():
    payload = omni_service.health_payload(SERVICE_NAME, BACKEND_VERSION, PROTOCOL_VERSION)
    payload["tools"] = _tools_payload()
    return payload


def _tools_payload() -> dict:
    """Best-effort paths/sources of the official tools used by this service."""
    from common import bundled_tools
    from core import gdb_runner, openocd_runner
    from core.esp_backend import EspSerialJtagBackend

    root = bundled_tools.bundled_tools_root()
    root_norm = os.path.normcase(str(root)) if root else ""

    def is_bundled(path: str | None) -> bool:
        return bool(path and root_norm and os.path.normcase(os.path.abspath(path)).startswith(root_norm))

    tools: dict = {}
    try:
        command = EspSerialJtagBackend._resolve_esptool()
        path = command[0] if command else None
        tools["esptool"] = {"path": path, "bundled": is_bundled(path)}
    except Exception as exc:  # noqa: BLE001
        tools["esptool"] = {"path": None, "bundled": False, "error": str(exc)}
    try:
        cfg = openocd_runner.resolve_openocd()
        tools["openocd"] = {"path": cfg["exe"], "scripts": cfg["scripts"],
                            "bundled": is_bundled(cfg["exe"])}
    except Exception as exc:  # noqa: BLE001
        tools["openocd"] = {"path": None, "bundled": False, "error": str(exc)}
    try:
        command = gdb_runner.resolve_gdb()
        path = command[0] if command else None
        tools["gdb"] = {"path": path, "bundled": is_bundled(path)}
    except Exception as exc:  # noqa: BLE001
        tools["gdb"] = {"path": None, "bundled": False, "error": str(exc)}
    return tools


def load_config_port():
    candidates = []
    explicit = os.environ.get("OMNI_DEV_CONFIG")
    if explicit:
        candidates.append(explicit)
    candidates.append(str(_ESP_DIR / "backend.config.json"))
    for config_path in candidates:
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            port = cfg.get("backendPort")
            return int(port) if port else None
        except Exception:
            continue
    return None


def _configure_stdio() -> None:
    if os.environ.get("PYTHONIOENCODING"):
        return
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, OSError, ValueError):
            pass


def main():
    _configure_stdio()
    parser = argparse.ArgumentParser(description="OMNI ESP Backend Server")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="listen port (default reads backend.config.json, otherwise auto)",
    )
    parser.add_argument("--host", type=str, default="127.0.0.1", help="listen host")
    parser.add_argument(
        "--log-level",
        type=str,
        default="info",
        choices=["debug", "info", "warning", "error"],
        help="logging level",
    )
    args = parser.parse_args()
    import logging

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper()),
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        stream=sys.stderr,
    )

    actual_port = args.port
    if actual_port is None:
        actual_port = load_config_port()
    if actual_port is None or actual_port == 0:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((args.host, 0))
            actual_port = sock.getsockname()[1]

    print(json.dumps({"port": actual_port}), flush=True)
    omni_service.publish_runtime(
        SERVICE_NAME, BACKEND_VERSION, PROTOCOL_VERSION, args.host, actual_port
    )
    atexit.register(omni_service.unpublish_runtime, SERVICE_NAME)

    config = uvicorn.Config(
        app,
        host=args.host,
        port=actual_port,
        log_level=args.log_level,
        access_log=False,
    )
    server = uvicorn.Server(config)
    app.state._server = server
    server.run()


if __name__ == "__main__":
    main()
