#!/usr/bin/env python3
"""OMNI Motor backend entrypoint (prints first-line JSON {"port": N})."""

from __future__ import annotations

import argparse
import atexit
import json
import os
import socket
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import uvicorn
import omni_motor

from common import omni_service
from omni_motor.backend.app import PROTOCOL_VERSION, SERVICE_NAME, create_app


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def main() -> None:
    parser = argparse.ArgumentParser(description="OMNI Motor backend")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("OMNI_MOTOR_PORT", "0")),
        help="listen port; 0 selects a free port",
    )
    parser.add_argument("--host", default="127.0.0.1", help="listen host")
    parser.add_argument(
        "--log-level",
        default="warning",
        choices=["debug", "info", "warning", "error"],
        help="uvicorn log level",
    )
    args = parser.parse_args()
    port = args.port if args.port > 0 else _pick_free_port()
    print(json.dumps({"port": port}), flush=True)
    omni_service.publish_runtime(
        SERVICE_NAME, omni_motor.__version__, PROTOCOL_VERSION, args.host, port
    )
    atexit.register(omni_service.unpublish_runtime, SERVICE_NAME)
    app = create_app()
    omni_service.install_owner_watchdog(SERVICE_NAME)
    config = uvicorn.Config(
        app,
        host=args.host,
        port=port,
        log_level=args.log_level,
        access_log=False,
    )
    server = uvicorn.Server(config)
    app.state._server = server
    server.run()


if __name__ == "__main__":
    main()
