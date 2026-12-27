"""Cross-service COM port lease shared by link (esptool) and bus (serial)."""

from __future__ import annotations

import json
import os
import re
import sys
import time


class ComLeaseError(RuntimeError):
    def __init__(self, port: str, owner: dict):
        self.port = port
        self.owner = owner or {}
        who = self.owner.get("service") or "unknown"
        operation = self.owner.get("operation") or "operation"
        pid = self.owner.get("pid") or "?"
        super().__init__(f"{port} 正被 {who} (pid {pid}, {operation}) 占用")


def lease_dir() -> str:
    env = os.environ.get("OMNI_COM_LEASE_DIR")
    if env:
        return os.path.abspath(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "omni-com")
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "omni-com")


def _lease_path(port: str) -> str:
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", str(port).upper())
    return os.path.join(lease_dir(), key + ".json")


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                    return True
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def _read(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def status(port: str) -> dict | None:
    path = _lease_path(port)
    owner = _read(path)
    if owner is None:
        return None
    if not _pid_alive(int(owner.get("pid") or 0)):
        try:
            os.remove(path)
        except OSError:
            pass
        return None
    return owner


def acquire(port: str, owner: str, service: str, operation: str) -> dict:
    os.makedirs(lease_dir(), exist_ok=True)
    path = _lease_path(port)
    payload = {
        "port": port,
        "owner": owner,
        "pid": os.getpid(),
        "service": service,
        "operation": operation,
        "acquired_at": time.time(),
    }
    for _ in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            current = _read(path)
            if current is not None and _pid_alive(int(current.get("pid") or 0)):
                raise ComLeaseError(port, current) from None
            try:
                os.remove(path)
            except OSError:
                pass
            continue
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        return payload
    current = _read(path) or {}
    raise ComLeaseError(port, current)


def release(port: str, owner: str | None = None) -> bool:
    path = _lease_path(port)
    current = _read(path)
    if current is None:
        return False
    if owner is not None and current.get("owner") != owner:
        return False
    try:
        os.remove(path)
        return True
    except OSError:
        return False
