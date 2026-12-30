#!/usr/bin/env python3
"""Build the pinned esptool 5.7.0 sidecar with PyInstaller.

Run with the Python that has PyInstaller installed; pass the site-packages of
the IDF venv that carries the pinned esptool package via --site-packages or
OMNI_ESPTOOL_SITE_PACKAGES. The resulting directory is
<out>/esptool/esptool.exe (plus its runtime files).
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENTRY = HERE / "esptool_sidecar_entry.py"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, help="sidecars root directory")
    parser.add_argument("--site-packages", default=os.environ.get("OMNI_ESPTOOL_SITE_PACKAGES", ""))
    parser.add_argument("--version", default="5.7.0")
    args = parser.parse_args()
    if args.site_packages:
        if not Path(args.site_packages).is_dir():
            print(f"site-packages not found: {args.site_packages}", file=sys.stderr)
            return 2
        sys.path.insert(0, args.site_packages)
        os.environ["PYTHONPATH"] = args.site_packages + os.pathsep + os.environ.get("PYTHONPATH", "")
    try:
        import esptool
        import PyInstaller  # noqa: F401
    except ImportError as exc:
        print(f"missing build dependency: {exc}", file=sys.stderr)
        return 2
    actual = getattr(esptool, "__version__", "")
    if actual != args.version:
        print(f"esptool version mismatch: {actual!r} != {args.version!r}", file=sys.stderr)
        return 2
    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    work = out_root / "_esptool_build" / "work"
    spec = out_root / "_esptool_build" / "spec"
    cmd = [
        sys.executable, "-B", "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
        "--name", "esptool", "--distpath", str(out_root), "--workpath", str(work),
        "--specpath", str(spec), "--collect-all", "esptool", "--hidden-import", "esptool._main",
        "--paths", str(HERE), str(ENTRY),
    ]
    print(" ".join(cmd), flush=True)
    subprocess.check_call(cmd)
    exe = out_root / "esptool" / "esptool.exe"
    if not exe.exists():
        print(f"expected output missing: {exe}", file=sys.stderr)
        return 1
    # Keep build scratch out of the installed sidecar directory.
    shutil.rmtree(out_root / "_esptool_build", ignore_errors=True)
    print(f"built {exe} ({exe.stat().st_size / 1024 / 1024:.1f} MB)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
