#!/usr/bin/env python3
"""Package the OMNI Motor Python service with PyInstaller (onedir).

Usage:
    python motor/build.py [--out <dist root>] [--clean]

Output:
    <out>/omni-motor-backend/omni-motor-backend.exe (+ _internal/)
    default out: <repo>/dist/motor
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
APP_NAME = "omni-motor-backend"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from common.backend_manifest import write_build_manifest  # noqa: E402
ENTRY_SCRIPT = BACKEND_DIR / "server.py"

REQUIRED_MODULES = ["fastapi", "uvicorn", "serial", "websockets", "PyInstaller"]

HIDDEN_IMPORTS = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "websockets",
    "websockets.asyncio",
    "websockets.asyncio.server",
    "websockets.sync",
    "serial",
    "serial.tools",
    "serial.tools.list_ports",
    "serial.tools.list_ports_windows",
    "serial.serialwin32",
    "serial.urlhandler",
    "common",
    "common.omni_service",
    "common.com_lease",
]


def check_python() -> None:
    missing = []
    for module in REQUIRED_MODULES:
        try:
            __import__(module)
        except ImportError:
            missing.append(module)
    if missing:
        print(
            "ERROR: Python missing required build packages: " + ", ".join(missing),
            file=sys.stderr,
        )
        print(
            "  pip install -r motor/requirements.txt pyinstaller",
            file=sys.stderr,
        )
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build OMNI Motor backend exe")
    parser.add_argument(
        "--out",
        default=str(PROJECT_ROOT / "dist" / "motor"),
        help="distribution root (default: <repo>/dist/motor)",
    )
    parser.add_argument("--clean", action="store_true", help="clean stale artifacts first")
    args = parser.parse_args()
    check_python()

    out_root = Path(args.out).resolve()
    app_dir = out_root / APP_NAME
    work_dir = out_root / "work"
    spec_dir = out_root / "spec"
    if args.clean:
        for path in (app_dir, work_dir, spec_dir):
            if path.exists():
                shutil.rmtree(path)
    out_root.mkdir(parents=True, exist_ok=True)

    cmd = [
        sys.executable,
        "-B",
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name",
        APP_NAME,
        "--distpath",
        str(out_root),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(spec_dir),
        "--paths",
        str(BACKEND_DIR),
        "--paths",
        str(PROJECT_ROOT),
        "--collect-submodules",
        "uvicorn",
        "--collect-submodules",
        "websockets",
        "--collect-submodules",
        "serial",
    ]
    for module in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", module])
    cmd.append(str(ENTRY_SCRIPT))

    print("[backend] " + " ".join(cmd))
    result = subprocess.run(cmd, cwd=str(PROJECT_ROOT))
    if result.returncode != 0:
        print("ERROR: PyInstaller failed", file=sys.stderr)
        raise SystemExit(result.returncode)
    exe = app_dir / f"{APP_NAME}.exe"
    if not exe.exists():
        print(f"ERROR: executable not found: {exe}", file=sys.stderr)
        raise SystemExit(1)
    write_build_manifest("motor", exe, PROJECT_ROOT)
    print(f"[backend] built {exe} ({exe.stat().st_size / (1024 * 1024):.1f} MB)")


if __name__ == "__main__":
    main()
