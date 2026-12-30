"""ESP32-S3 USB-JTAG transport backed by the official OpenOCD sidecar."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from typing import Callable

from common import target_lease

from . import openocd_runner as ocd
from . import gdb_runner as gdb
from .esp_backend import EspError, esp_backend as _serial_backend


def _map_error(exc: Exception) -> EspError:
    if isinstance(exc, EspError):
        return exc
    if isinstance(exc, ocd.OpenOcdError):
        return EspError(str(exc), exc.status_code)
    if isinstance(exc, gdb.GdbError):
        return EspError(str(exc), exc.status_code)
    return EspError(f"OpenOCD 操作失败: {exc}", 500)


class EspJtagBackend:
    """USB-JTAG operations and long-lived debug sessions for ESP channels."""

    def __init__(self, *, channel_provider: Callable[[str], dict] | None = None,
                 runner: Callable = subprocess.run,
                 openocd_provider: Callable[[], dict] | None = None,
                 session_factory: Callable = ocd.OpenOcdSession,
                 settle_seconds: float = 0.5, poll_seconds: float = 0.02):
        self._channel_provider = channel_provider or _serial_backend.get_channel
        self._runner = runner
        self._openocd_provider = openocd_provider or ocd.resolve_openocd
        self._session_factory = session_factory
        self._settle_seconds = float(settle_seconds)
        self._poll_seconds = float(poll_seconds)
        self._sessions: dict[str, object] = {}
        self._lease_owners: dict[str, str] = {}
        self._breakpoints: dict[str, list[dict]] = {}
        self._elf: dict[str, str] = {}
        self._lock = threading.RLock()

    # ── helpers ──────────────────────────────────────────────
    def channel(self, uid: str) -> dict:
        try:
            return self._channel_provider(uid)
        except EspError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise EspError(f"未找到 ESP 通道: {uid}", 404) from exc

    def _config(self) -> dict:
        try:
            return self._openocd_provider()
        except ocd.OpenOcdError as exc:
            raise EspError(str(exc), exc.status_code) from None

    @staticmethod
    def _owner(uid: str) -> str:
        return f"esp:jtag:{uid}:{os.getpid()}"

    def _acquire(self, uid: str, operation: str) -> str:
        owner = self._owner(uid)
        try:
            target_lease.acquire(uid, owner, "esp", operation)
        except target_lease.TargetLeaseError as exc:
            raise EspError(
                f"{exc}（请先停止 esptool 操作或关闭占用该目标的调试会话）", 409) from None
        return owner

    def _release(self, uid: str, owner: str) -> None:
        target_lease.release(uid, owner)

    # ── flash / reset (one-shot OpenOCD) ─────────────────────
    def program(self, uid: str, file_path: str, base_address: int = 0,
                verify: bool = True, reset: bool = True, erase: str = "sector",
                req: dict | None = None) -> dict:
        channel = self.channel(uid)
        config = self._config()
        options = req or {}
        if base_address is None:
            base_address = int(options.get("flash_offset", 0) or 0)
        if erase == "chip":
            raise EspError(
                "USB-JTAG 烧录暂不支持 --erase chip；请使用默认 sector 或 --transport cdc/esptool", 501)
        timeout = int(options.get("timeout", 240))
        self.debug_stop(uid)
        owner = self._acquire(uid, "jtag-flash")
        try:
            result = ocd.program(
                config, file_path, int(base_address), bool(verify), bool(reset),
                timeout, self._runner)
        except ocd.OpenOcdError as exc:
            raise _map_error(exc) from None
        finally:
            self._release(uid, owner)
        result["port"] = channel.get("port")
        result["uid"] = uid
        return result

    def verify(self, uid: str, file_path: str, base_address: int = 0,
               req: dict | None = None) -> dict:
        raise EspError(
            "USB-JTAG 暂不支持单独 verify；烧录时已默认校验，或使用 --transport cdc（esptool）", 501)

    def erase(self, uid: str, erase_type: str = "chip", address: int = 0,
              size: int = 0, req: dict | None = None) -> dict:
        raise EspError(
            "USB-JTAG 暂不支持 erase；请使用 --transport cdc（esptool）", 501)

    def readback(self, uid: str, address: int, size: int, output_path: str = "",
                 req: dict | None = None) -> dict:
        raise EspError(
            "USB-JTAG 暂不支持 read；请使用 --transport cdc（esptool）", 501)

    def reset(self, uid: str, run: bool = True, req: dict | None = None) -> dict:
        channel = self.channel(uid)
        config = self._config()
        self.debug_stop(uid)
        owner = self._acquire(uid, "jtag-reset")
        try:
            result = ocd.reset_target(config, halt=not run, timeout=60, runner=self._runner)
        except ocd.OpenOcdError as exc:
            raise _map_error(exc) from None
        finally:
            self._release(uid, owner)
        result["port"] = channel.get("port")
        result["uid"] = uid
        return result

    def capabilities(self) -> list[str]:
        return list(ocd.JTAG_CAPABILITIES)

    # ── debug session ────────────────────────────────────────
    def _session(self, uid: str):
        with self._lock:
            session = self._sessions.get(uid)
            if session is not None and session.is_alive():
                return session
            if session is not None:
                try:
                    session.stop()
                except Exception:  # noqa: BLE001
                    pass
                old_owner = self._lease_owners.pop(uid, None)
                if old_owner:
                    self._release(uid, old_owner)
                self._sessions.pop(uid, None)
            # Validate uid (raises 404) before taking the target lease.
            self.channel(uid)
            config = self._config()
            owner = self._acquire(uid, "jtag-debug")
            try:
                session = self._session_factory(config, uid)
                session.start()
                self._reapply_breakpoints(uid, session)
            except Exception as exc:  # noqa: BLE001
                try:
                    session.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._release(uid, owner)
                raise _map_error(exc) from None
            self._sessions[uid] = session
            self._lease_owners[uid] = owner
            return session

    def _call(self, uid: str, fn: Callable, *args, **kwargs) -> dict:
        session = self._session(uid)
        try:
            return fn(session, *args, **kwargs)
        except ocd.OpenOcdError as exc:
            raise _map_error(exc) from None

    def debug_status(self, uid: str) -> dict:
        return self._call(uid, lambda s: s.status())

    def debug_session_info(self, uid: str) -> dict:
        return self._call(uid, lambda s: s.status())

    def debug_halt(self, uid: str) -> dict:
        return self._call(uid, lambda s: s.halt())

    def debug_run(self, uid: str) -> dict:
        session = self._session(uid)
        try:
            before = session.status()
            if before.get("state") == "running":
                return before
            session.resume()
            after = self._settle_status(session)
        except ocd.OpenOcdError as exc:
            raise _map_error(exc) from None
        if self._is_di_halt(after):
            return self._recover_stale_debug(uid)
        return after

    def debug_reset(self, uid: str, mode: str = "halt") -> dict:
        session = self._session(uid)
        if mode != "run":
            try:
                result = session.reset(mode)
                if mode == "halt":
                    self._ensure_breakpoints(uid, session)
            except ocd.OpenOcdError as exc:
                raise _map_error(exc) from None
            return result
        # Reset-halt, restore breakpoints, then resume; OpenOCD clears the
        # debug controller's breakpoints on reset, and this also lets an
        # early breakpoint be hit after a recovery reset.
        try:
            session.reset("halt")
            self._ensure_breakpoints(uid, session)
            session.resume()
            status = self._settle_status(session)
        except ocd.OpenOcdError as exc:
            raise _map_error(exc) from None
        if self._is_di_halt(status):
            return self._recover_stale_debug(uid)
        return status

    # DEBUGCAUSE.DI: the core re-enters debug mode on resume (stale debug state).
    _DEBUGCAUSE_DI = 0x20

    @classmethod
    def _is_di_halt(cls, status: dict) -> bool:
        cause = status.get("debugcause")
        return (status.get("state") == "halted" and isinstance(cause, int)
                and bool(cause & cls._DEBUGCAUSE_DI))

    def _settle_status(self, session, window: float | None = None) -> dict:
        """Wait for a resume to settle so stale DI halts are observable."""
        deadline = time.monotonic() + (
            self._settle_seconds if window is None else window)
        while True:
            status = session.status()
            if status.get("state") != "running":
                return status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return status
            time.sleep(min(self._poll_seconds, remaining))

    @staticmethod
    def _recovered(status: dict, action: str) -> dict:
        return {**status, "success": True, "recovered": True,
                "recovery_reason": "stale-debugcause-di",
                "recovery_action": action}

    def _reapply_breakpoints(self, uid: str, session) -> None:
        for bp in self._breakpoints.get(uid, []):
            if not bp.get("enabled", True):
                continue
            session.add_breakpoint(
                int(bp["address"]), int(bp.get("length", 2)),
                bool(bp.get("hardware", True)))

    def _ensure_breakpoints(self, uid: str, session) -> None:
        """Re-add stored breakpoints that a reset cleared, skipping survivors."""
        present = {
            int(item["address"])
            for item in session.list_breakpoints().get("breakpoints", [])
        }
        for bp in self._breakpoints.get(uid, []):
            if not bp.get("enabled", True):
                continue
            address = int(bp["address"])
            if address in present:
                continue
            session.add_breakpoint(
                address, int(bp.get("length", 2)),
                bool(bp.get("hardware", True)))
            present.add(address)

    def _recover_stale_debug(self, uid: str) -> dict:
        """Recover a DI halt that cannot resume; only called from run/reset."""
        session = self._sessions.get(uid)
        if session is not None and session.is_alive():
            try:
                session.reset("halt")
                self._ensure_breakpoints(uid, session)
                session.resume()
                status = self._settle_status(session)
                if not self._is_di_halt(status):
                    return self._recovered(status, "session_reset")
            except ocd.OpenOcdError:
                pass
        # A hard-killed OpenOCD can leave the core in a state that even
        # in-session reset cannot clear; use a fresh official OpenOCD reset.
        self.debug_stop(uid)
        try:
            config = self._config()
            ocd.reset_target(config, halt=True, timeout=60, runner=self._runner)
            session = self._session(uid)
            session.resume()
            status = self._settle_status(session)
        except ocd.OpenOcdError as exc:
            raise _map_error(exc) from None
        if self._is_di_halt(status):
            raise EspError(
                "检测到陈旧 ESP 调试状态（DEBUGCAUSE.DI），自动复位后目标仍未恢复运行；"
                "请重新上电或执行 `omni flash reset --transport jtag` 后再试", 503)
        return self._recovered(status, "openocd_reset")

    def debug_step(self, uid: str, mode: str = "into") -> dict:
        if mode != "into":
            raise EspError(
                "ESP USB-JTAG 目前只支持指令级 debug step --mode into；"
                "GDB 的 next/finish 在本固件上实测会挂起，over/out 暂未实现", 501)
        return self._call(uid, lambda s: s.step())

    def elf_load(self, uid: str, path: str) -> dict:
        import os
        self.channel(uid)
        exact = os.path.abspath(os.path.expanduser(path))
        if not os.path.isfile(exact):
            raise EspError(f"ELF 文件不存在: {exact}", 400)
        with self._lock:
            self._elf[uid] = exact
        return {"success": True, "path": exact, "loaded": True,
                "source_files": [], "function_count": 0, "disasm_available": True}

    def elf_info(self, uid: str) -> dict:
        path = self._elf.get(uid)
        return {"success": True, "loaded": bool(path), "path": path or "",
                "source_files": []}

    def _require_elf(self, uid: str) -> str:
        path = self._elf.get(uid)
        if not path:
            raise EspError("ESP 源码级调试需要先执行 `omni debug elf load <elf>`", 409)
        import os
        if not os.path.isfile(path):
            raise EspError(f"已加载的 ELF 文件不存在: {path}", 409)
        return path

    def _gdb(self, uid: str, commands: list[str], timeout: int = 20) -> str:
        session = self._session(uid)
        elf = self._require_elf(uid)
        try:
            return gdb.run_batch(session.gdb_port, elf, commands, timeout=timeout)
        except gdb.GdbError as exc:
            raise _map_error(exc) from None

    def _require_halted(self, uid: str):
        session = self._session(uid)
        try:
            if session.state() != "halted":
                raise EspError("目标正在运行；请先执行 debug halt", 409)
        except ocd.OpenOcdError as exc:
            raise _map_error(exc) from None
        return session

    def debug_stack(self, uid: str, with_locals: bool = False) -> dict:
        session = self._require_halted(uid)
        text = self._gdb(uid, ["bt"])
        frames = gdb.parse_backtrace(text)
        return {"success": True, "frames": frames, "pc": session.status().get("pc"),
                "sp": None, "lr": None, "transport": "jtag"}

    def debug_locals(self, uid: str) -> dict:
        self._require_halted(uid)
        args_text = self._gdb(uid, ["info args"])
        locals_text = self._gdb(uid, ["info locals"])
        variables = gdb.parse_variables(args_text)
        for var in variables:
            var["is_param"] = True
        variables.extend(gdb.parse_variables(locals_text))
        return {"success": True, "state": "halted",
                "locals": {"signature": "", "ret": "", "variables": variables},
                "transport": "jtag"}

    def debug_disasm(self, uid: str, address: int, length: int = 64,
                     max_instructions: int = 32) -> dict:
        self._require_halted(uid)
        if address < 0 or length <= 0:
            raise EspError("反汇编地址/长度无效", 400)
        end = address + length
        text = self._gdb(uid, [f"disassemble /r 0x{address:x},0x{end:x}"])
        rows = gdb.parse_disassemble(text)[:max(1, max_instructions)]
        return {"success": True, "address": address, "length": length,
                "rows": rows, "count": len(rows), "transport": "jtag"}

    def debug_src_files(self, uid: str) -> dict:
        import os
        files = [{"path": p, "name": os.path.basename(p), "size": 0}
                 for p in self._source_paths(uid)]
        return {"success": True, "files": files, "transport": "jtag"}

    def _source_paths(self, uid: str) -> list[str]:
        text = self._gdb(uid, ["info sources"])
        return gdb.parse_info_sources(text)

    def _resolve_source_path(self, uid: str, file_path: str) -> str:
        import os
        wanted = file_path.replace("\\", "/")
        if os.path.isfile(wanted):
            return wanted
        try:
            paths = self._source_paths(uid)
        except EspError:
            paths = []
        for path in paths:
            norm = path.replace("\\", "/")
            if norm.endswith("/" + wanted.lstrip("/")) or norm == wanted or \
                    os.path.basename(norm).lower() == os.path.basename(wanted).lower():
                return path
        return file_path

    def debug_eval(self, uid: str, expression: str) -> dict:
        if not expression:
            raise EspError("表达式不能为空", 400)
        self._require_halted(uid)
        import re
        text = self._gdb(uid, [f"print {expression}", f"whatis {expression}"])
        value = None
        for line in text.splitlines():
            match = re.match(r"^\$\d+\s*=\s*(.*)$", line.strip())
            if match:
                value = match.group(1)
                break
        type_match = re.search(r"type\s*=\s*(.+)", text)
        info = {
            "name": expression,
            "type": type_match.group(1).strip() if type_match else "",
            "value": value,
            "available": value is not None,
            "children": [],
        }
        return {"success": True, "info": info, "state": "halted", "transport": "jtag"}

    def debug_src_line(self, uid: str, address: int) -> dict:
        if address < 0:
            raise EspError("地址无效", 400)
        text = self._gdb(uid, [f"info line *0x{address:x}"])
        line = gdb.parse_line_info(text)
        return {"success": True, "line": line, "address": address, "transport": "jtag"}

    def debug_src_symbol(self, uid: str, name: str) -> dict:
        if not name:
            raise EspError("符号名不能为空", 400)
        text = self._gdb(uid, [f"info line {name}"])
        line = gdb.parse_line_info(text)
        address = gdb.parse_info_line(text)
        symbol = None
        if address is not None:
            symbol = {"name": name, "address": address,
                      "file": (line or {}).get("file", ""),
                      "line": (line or {}).get("line"), "type": "", "size": None}
        return {"success": True, "symbol": symbol, "transport": "jtag"}

    def debug_functions(self, uid: str, filter_text: str = "",
                        offset: int = 0, limit: int = 200) -> dict:
        command = "info functions" + (f" {filter_text}" if filter_text else "")
        text = self._gdb(uid, [command])
        funcs = gdb.parse_functions(text)
        total = len(funcs)
        offset = max(0, int(offset))
        limit = max(1, int(limit))
        return {"success": True, "functions": funcs[offset:offset + limit],
                "total": total, "offset": offset, "transport": "jtag"}

    def debug_callgraph(self, uid: str, address: int) -> dict:
        if address < 0:
            raise EspError("地址无效", 400)
        text = self._gdb(uid, [f"info symbol 0x{address:x}",
                               f"disassemble 0x{address:x},0x{address + 0x400:x}"])
        import re
        fname = ""
        for line in text.splitlines():
            match = re.match(r"^\s*([^\s].*?)\s+in section\s+", line)
            if match:
                fname = match.group(1).strip()
                break
        callees = gdb.parse_call_targets(text)
        return {"success": True, "function": {"name": fname, "address": address},
                "callees": callees, "transport": "jtag"}

    def debug_bp_add(self, uid: str, address: int, length: int = 2,
                     hardware: bool = True) -> dict:
        result = self._call(uid, lambda s: s.add_breakpoint(address, length, hardware))
        with self._lock:
            items = [bp for bp in self._breakpoints.get(uid, [])
                     if int(bp["address"]) != int(address)]
            items.append({"address": int(address), "length": int(length),
                          "hardware": bool(hardware), "enabled": True})
            self._breakpoints[uid] = items
        return result

    def debug_bp_add_source(self, uid: str, file_path: str, line: int,
                            length: int = 2) -> dict:
        if not file_path or line <= 0:
            raise EspError("ESP 源码行断点需要 --file 和 --line（正整数）", 400)
        self._require_halted(uid)
        resolved = self._resolve_source_path(uid, file_path)
        spec = f"{resolved}:{int(line)}"
        try:
            text = self._gdb(uid, [f"info line {spec}"])
        except EspError:
            raise
        address = gdb.parse_info_line(text)
        if address is None:
            raise EspError(f"GDB 未找到源码行 {spec}（确认已加载匹配 ELF，路径为 ELF 内记录路径或其匹配形式）", 400)
        result = self.debug_bp_add(uid, address, length, True)
        source = {"file": file_path, "line": int(line)}
        with self._lock:
            for bp in self._breakpoints.get(uid, []):
                if int(bp["address"]) == int(address):
                    bp["source"] = dict(source)
        result["source"] = dict(source)
        return result

    def debug_bp_set_enabled_source(self, uid: str, file_path: str, line: int,
                                    enabled: bool) -> dict:
        self._require_halted(uid)
        resolved = self._resolve_source_path(uid, file_path)
        try:
            text = self._gdb(uid, [f"info line {resolved}:{int(line)}"])
        except EspError:
            raise
        address = gdb.parse_info_line(text)
        if address is None:
            raise EspError(f"GDB 未找到源码行 {file_path}:{line}", 400)
        return self.debug_bp_set_enabled(uid, address, enabled)

    def debug_bp_list(self, uid: str) -> dict:
        data = self._call(uid, lambda s: s.list_breakpoints())
        with self._lock:
            stored = [
                {**bp, **({"source": dict(bp["source"])} if bp.get("source") else {})}
                for bp in self._breakpoints.get(uid, [])
            ]
        active = {
            int(item["address"])
            for item in data.get("breakpoints", [])
            if isinstance(item, dict) and "address" in item
        }
        data["configured_breakpoints"] = [
            {**bp, "active": int(bp["address"]) in active}
            for bp in stored
        ]
        return data

    def debug_bp_set_enabled(self, uid: str, address: int, enabled: bool) -> dict:
        with self._lock:
            items = self._breakpoints.get(uid, [])
            bp = next((b for b in items if int(b["address"]) == int(address)), None)
            if bp is None:
                raise EspError(f"断点不存在: 0x{int(address):08X}", 404)
            if enabled:
                session = self._session(uid)
                try:
                    session.add_breakpoint(int(address), int(bp.get("length", 2)),
                                           bool(bp.get("hardware", True)))
                except ocd.OpenOcdError as exc:
                    raise _map_error(exc) from None
                bp["enabled"] = True
            else:
                session = self._sessions.get(uid)
                if session is not None and session.is_alive():
                    try:
                        session.remove_breakpoint(int(address))
                    except ocd.OpenOcdError as exc:
                        raise _map_error(exc) from None
                bp["enabled"] = False
        return {"success": True, "address": int(address), "enabled": bool(enabled),
                "transport": "jtag"}

    def debug_bp_remove(self, uid: str, address: int) -> dict:
        result = self._call(uid, lambda s: s.remove_breakpoint(address))
        with self._lock:
            self._breakpoints[uid] = [
                bp for bp in self._breakpoints.get(uid, [])
                if int(bp["address"]) != int(address)]
        return result

    def debug_bp_clear(self, uid: str) -> dict:
        with self._lock:
            self._breakpoints.pop(uid, None)
            session = self._sessions.get(uid)
        if session is not None and session.is_alive():
            try:
                session.clear_breakpoints()
            except ocd.OpenOcdError as exc:
                raise _map_error(exc) from None
        return {"success": True, "cleared": True, "uid": uid}

    def debug_regs(self, uid: str) -> dict:
        return self._call(uid, lambda s: s.registers())

    def debug_mem_read(self, uid: str, address: int, size: int,
                       width: int = 8) -> dict:
        return self._call(uid, lambda s: s.read_memory(address, size, width))

    def debug_mem_write(self, uid: str, address: int, width: int,
                        values: list[int]) -> dict:
        return self._call(uid, lambda s: s.write_memory(address, width, values))

    def debug_stop(self, uid: str) -> dict:
        with self._lock:
            session = self._sessions.pop(uid, None)
            owner = self._lease_owners.pop(uid, None)
        if session is not None:
            try:
                session.stop()
            except Exception:  # noqa: BLE001
                pass
        if owner:
            self._release(uid, owner)
        return {"success": True, "stopped": True, "uid": uid}

    def shutdown(self) -> None:
        with self._lock:
            sessions = list(self._sessions.items())
            owners = dict(self._lease_owners)
            self._sessions.clear()
            self._lease_owners.clear()
        for _uid, session in sessions:
            try:
                session.stop()
            except Exception:  # noqa: BLE001
                pass
        for uid, owner in owners.items():
            self._release(uid, owner)


jtag_backend = EspJtagBackend()
