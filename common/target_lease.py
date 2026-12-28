"""Cross-process device-level target lease for ESP flash/debug operations.

The COM lease (``com_lease``) only protects the CDC serial handle; JTAG does
not open that handle, so a separate lock keyed by the ESP channel uid keeps
esptool flashes and OpenOCD sessions from touching the same chip at once.
Serial monitors intentionally do not take this lease: CDC traffic may coexist
with a JTAG debug session.
"""

from __future__ import annotations

import json
import os
import re
import time

from .com_lease import _pid_alive, _read


class TargetLeaseError(RuntimeError):
    def __init__(self, target: str, owner: dict):
        self.target = target
        self.owner = owner or {}
        who = self.owner.get("service") or "unknown"
        operation = self.owner.get("operation") or "operation"
        pid = self.owner.get("pid") or "?"
        super().__init__(f"目标 {target} 正被 {who} (pid {pid}, {operation}) 占用")


def lease_dir() -> str:
    env = os.environ.get("OMNI_TARGET_LEASE_DIR")
    if env:
        return os.path.abspath(env)
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "omni-target")
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "omni-target")


def _lease_path(target: str) -> str:
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", str(target).lower())
    return os.path.join(lease_dir(), key + ".json")


def status(target: str) -> dict | None:
    path = _lease_path(target)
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


def acquire(target: str, owner: str, service: str, operation: str) -> dict:
    os.makedirs(lease_dir(), exist_ok=True)
    path = _lease_path(target)
    payload = {
        "target": target,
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
                raise TargetLeaseError(target, current) from None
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
    raise TargetLeaseError(target, current)


def release(target: str, owner: str | None = None) -> bool:
    path = _lease_path(target)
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
