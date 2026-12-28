"""Locate official ESP tool sidecars bundled next to the frozen ESP service."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def bundled_tools_root() -> Path | None:
    """Return the sidecars directory, or None when no bundle is active.

    Precedence: explicit OMNI_BUNDLED_TOOLS_DIR (tests/troubleshooting), frozen
    executable directory, then the development dist layout (if present).
    """
    override = os.environ.get("OMNI_BUNDLED_TOOLS_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).resolve().parent / "sidecars"
        return root if root.is_dir() else None
    repo = Path(__file__).resolve().parent.parent
    root = repo / "dist" / "esp" / "omni-esp-backend" / "sidecars"
    return root if root.is_dir() else None


def bundled_tool(*parts: str) -> str | None:
    root = bundled_tools_root()
    if root is None:
        return None
    path = root.joinpath(*parts)
    return str(path) if path.is_file() else None


def bundled_dir(*parts: str) -> str | None:
    root = bundled_tools_root()
    if root is None:
        return None
    path = root.joinpath(*parts)
    return str(path) if path.is_dir() else None
