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
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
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
    "core.commander_backend",
    "core.esp_backend",
    "core.jtag_backend",
    "core.openocd_runner",
    "core.gdb_runner",
    "common",
    "common.omni_service",
    "common.com_lease",
    "common.target_lease",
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


def _first_existing(patterns: list[str]) -> str | None:
    import glob
    for pattern in patterns:
        found = sorted(glob.glob(pattern), reverse=True)
        if found:
            return found[0]
    return None


def _find_openocd_root() -> Path | None:
    override = os.environ.get("OMNI_OPENOCD", "").strip().strip('"')
    exe = override.split()[0] if override else None
    if not exe or not Path(exe).is_file():
        idf = os.environ.get("IDF_TOOLS_PATH", "")
        exe = _first_existing([
            os.path.join(idf, "tools", "openocd-esp32", "*", "openocd-esp32", "bin", "openocd.exe"),
            os.path.join(idf, "openocd-esp32", "*", "openocd-esp32", "bin", "openocd.exe"),
        ]) if idf else None
    if not exe:
        return None
    root = Path(exe).resolve().parent.parent
    return root if (root / "share" / "openocd" / "scripts").is_dir() else None


def _find_gdb_root() -> Path | None:
    override = os.environ.get("OMNI_GDB", "").strip().strip('"')
    exe = override.split()[0] if override else None
    if not exe or not Path(exe).is_file():
        idf = os.environ.get("IDF_TOOLS_PATH", "")
        exe = _first_existing([
            os.path.join(idf, "tools", "xtensa-esp-elf-gdb", "*", "xtensa-esp-elf-gdb",
                         "bin", "xtensa-esp32s3-elf-gdb.exe"),
        ]) if idf else None
    if not exe:
        return None
    root = Path(exe).resolve().parent.parent
    return root if (root / "bin").is_dir() else None


def _find_esptool_site_packages() -> str | None:
    override = os.environ.get("OMNI_ESPTOOL_SITE_PACKAGES", "").strip()
    if override and Path(override).is_dir():
        return override
    idf = os.environ.get("IDF_TOOLS_PATH", "")
    if not idf:
        return None
    return _first_existing([
        os.path.join(idf, "tools", "python", "*", "venv", "Lib", "site-packages"),
        os.path.join(idf, "python_env", "*", "Lib", "site-packages"),
    ])


def _record_version_if_possible(tool: dict, exe: Path, args_list: list[str]) -> None:
    try:
        result = subprocess.run([str(exe), *args_list], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=15)
        output = (result.stdout or result.stderr or "").strip()
        tool["version_output"] = output.splitlines()[0][:200] if output else ""
    except Exception as exc:  # noqa: BLE001
        tool["version_output"] = f"<unavailable: {exc}>"


def stage_sidecars(dest_dir: Path, python_exe: str) -> None:
    """Copy official ESP tools next to the frozen backend and write manifest/licenses."""
    sidecars = dest_dir / "sidecars"
    sidecars.mkdir(parents=True, exist_ok=True)
    manifest = {"generated_at": datetime.now(timezone.utc).isoformat(), "tools": {}}
    licenses = sidecars / "licenses"
    licenses.mkdir(exist_ok=True)

    ocd_root = _find_openocd_root()
    if ocd_root is None:
        raise RuntimeError("OpenOCD not found for sidecar staging (set OMNI_OPENOCD or IDF_TOOLS_PATH)")
    ocd_dest = sidecars / "openocd"
    if ocd_dest.exists():
        shutil.rmtree(ocd_dest)
    shutil.copytree(ocd_root, ocd_dest)
    manifest["tools"]["openocd"] = {
        "path": "sidecars/openocd/bin/openocd.exe", "source": str(ocd_root),
    }
    _record_version_if_possible(manifest["tools"]["openocd"], ocd_dest / "bin" / "openocd.exe",
                                ["--version"])
    for name in ("COPYING", "COPYING.txt", "LICENSE", "LICENSE.txt"):
        for path in ocd_root.rglob(name):
            if path.is_file():
                shutil.copy2(path, licenses / f"openocd-{path.name}")

    gdb_root = _find_gdb_root()
    if gdb_root is None:
        raise RuntimeError("GDB not found for sidecar staging (set OMNI_GDB or IDF_TOOLS_PATH)")
    gdb_dest = sidecars / "gdb"
    if gdb_dest.exists():
        shutil.rmtree(gdb_dest)
    shutil.copytree(gdb_root, gdb_dest)
    manifest["tools"]["gdb"] = {
        "path": "sidecars/gdb/bin/xtensa-esp32s3-elf-gdb.exe", "source": str(gdb_root),
    }
    _record_version_if_possible(manifest["tools"]["gdb"],
                                gdb_dest / "bin" / "xtensa-esp32s3-elf-gdb.exe", ["--version"])
    for name in ("COPYING", "COPYING3", "COPYING3.LIB", "LICENSE", "LICENSE.txt"):
        for path in gdb_root.rglob(name):
            if path.is_file():
                shutil.copy2(path, licenses / f"gdb-{path.name}")

    esptool_exe = sidecars / "esptool" / "esptool.exe"
    if not esptool_exe.exists():
        site = _find_esptool_site_packages()
        script = BACKEND_DIR / "scripts" / "build_esptool_sidecar.py"
        cmd = [python_exe, "-B", str(script), "--out", str(sidecars)]
        if site:
            cmd.extend(["--site-packages", site])
        log("building esptool sidecar: " + " ".join(cmd))
        subprocess.check_call(cmd)
    if not esptool_exe.exists():
        raise RuntimeError(f"esptool sidecar missing after build: {esptool_exe}")
    manifest["tools"]["esptool"] = {
        "path": "sidecars/esptool/esptool.exe",
    }
    _record_version_if_possible(manifest["tools"]["esptool"], esptool_exe, ["version"])
    for pattern in ("esptool-*.dist-info/LICENSE*", "esptool-*.dist-info/NOTICE*"):
        site = _find_esptool_site_packages()
        if site:
            for path in Path(site).glob(pattern):
                if path.is_file():
                    shutil.copy2(path, licenses / f"esptool-{path.name}")
    (licenses / "THIRD_PARTY_NOTICES.md").write_text(
        "# Third-party tools bundled as separate executables\n\n"
        "- esptool 5.7.0 (GPL-2.0-or-later)\n"
        "- OpenOCD espressif fork v0.12.0-esp32-20260831 (GPL-2.0)\n"
        "- xtensa-esp32s3-elf-gdb 17.1 (GPLv3)\n\n"
        "These tools are invoked as separate processes. Their license texts and\n"
        "source-availability notices accompany this distribution; see sidecars/licenses.\n",
        encoding="utf-8",
    )
    (sidecars / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"staged sidecars: openocd, gdb, esptool at {sidecars}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build OMNI ESP backend")
    parser.add_argument("--clean", action="store_true", help="clean stale artifacts first")
    parser.add_argument("--no-sidecars", action="store_true",
                        help="skip copying/building official tool sidecars (development build)")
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
    python_exe = ensure_python(args.python)
    build(python_exe)
    if not args.no_sidecars:
        stage_sidecars(DIST_DIR / APP_NAME, python_exe)


if __name__ == "__main__":
    main()
