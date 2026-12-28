#!/usr/bin/env python3
"""Package the OMNI ESP service with PyInstaller (onedir).

Usage:
    python esp/build.py [--out <dist root>] [--clean] [--python PATH]

Output:
    <out>/omni-esp-backend/omni-esp-backend.exe (+ _internal/)
    default out: <repo>/dist/esp
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent
REPO_ROOT = BACKEND_DIR.parent
ENTRY_SCRIPT = BACKEND_DIR / "server.py"
APP_NAME = "omni-esp-backend"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from common.backend_manifest import write_build_manifest  # noqa: E402

DIST_DIR = REPO_ROOT / "dist" / "esp"
BUILD_DIR = DIST_DIR / "work"
SPEC_DIR = DIST_DIR / "spec"

REQUIRED_PACKAGES = ["fastapi", "uvicorn", "pydantic", "serial", "PyInstaller"]

HIDDEN_IMPORTS = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "api.esp",
    "api.system",
    "core.esp_backend",
    "common",
    "common.omni_service",
    "common.com_lease",
    "serial",
    "serial.tools",
    "serial.tools.list_ports",
    "serial.tools.list_ports_windows",
    "serial.serialwin32",
    "serial.urlhandler",
]


def set_output_dir(out: str | None) -> None:
    global DIST_DIR, BUILD_DIR, SPEC_DIR
    DIST_DIR = Path(out).resolve() if out else REPO_ROOT / "dist" / "esp"
    BUILD_DIR = DIST_DIR / "work"
    SPEC_DIR = DIST_DIR / "spec"


def log(msg: str) -> None:
    print(f"[build] {msg}", flush=True)


def check_package(python_exe: str, package: str) -> bool:
    try:
        subprocess.run(
            [python_exe, "-c", f"import {package}"],
            check=True,
            capture_output=True,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def ensure_python(python_exe: str | None) -> str:
    py = python_exe or sys.executable
    try:
        subprocess.run([py, "--version"], check=True, capture_output=True, text=True)
    except (FileNotFoundError, subprocess.CalledProcessError):
        log(f"ERROR: Python not found at '{py}'")
        sys.exit(1)
    missing = [pkg for pkg in REQUIRED_PACKAGES if not check_package(py, pkg)]
    if missing:
        log(f"ERROR: Missing packages in {py}: {', '.join(missing)}")
        log(f"  Install them with: {py} -m pip install -r esp/requirements.txt pyinstaller")
        sys.exit(1)
    return py


def build(python_exe: str) -> None:
    if DIST_DIR.exists() and SPEC_DIR.exists():
        for stale in SPEC_DIR.glob("*.spec"):
            stale.unlink()
    for directory in (DIST_DIR, BUILD_DIR, SPEC_DIR):
        directory.mkdir(parents=True, exist_ok=True)

    cmd = [
        python_exe,
        "-B",
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name",
        APP_NAME,
        "--distpath",
        str(DIST_DIR),
        "--workpath",
        str(BUILD_DIR),
        "--specpath",
        str(SPEC_DIR),
        "--paths",
        str(BACKEND_DIR),
        "--paths",
        str(REPO_ROOT),
    ]
    for module in HIDDEN_IMPORTS:
        cmd.extend(["--hidden-import", module])
    cmd.append(str(ENTRY_SCRIPT))

    log(" ".join(cmd))
    subprocess.check_call(cmd, cwd=str(BACKEND_DIR))
    exe = DIST_DIR / APP_NAME / (f"{APP_NAME}.exe" if sys.platform == "win32" else APP_NAME)
    if not exe.exists():
        log(f"ERROR: Expected output not found at {exe}")
        sys.exit(1)
    write_build_manifest("esp", exe, REPO_ROOT)
    log(f"built {exe} ({exe.stat().st_size / (1024 * 1024):.1f} MB)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build OMNI ESP backend")
    parser.add_argument("--clean", action="store_true", help="clean stale artifacts first")
    parser.add_argument("--python", default=None, help="Python executable to use")
    parser.add_argument(
        "--out",
        default=None,
        help=f"输出根目录（产物在 <out>/{APP_NAME}/），默认 <repo>/dist/esp",
    )
    args = parser.parse_args()
    set_output_dir(args.out)
    if args.clean:
        for path in (DIST_DIR / APP_NAME, BUILD_DIR, SPEC_DIR):
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
    build(ensure_python(args.python))


if __name__ == "__main__":
    main()
