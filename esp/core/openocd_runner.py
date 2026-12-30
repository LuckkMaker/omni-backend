"""OpenOCD sidecar discovery/execution and a TCL-RPC debug session for ESP32-S3.

OpenOCD is the official Espressif JTAG backend (see the M23-9 spike).  One-shot
commands cover flashing/reset; a long-lived process with dynamically allocated
GDB/TCL ports covers debugging.  The TCL RPC framing is the OpenOCD protocol:
send ``<command>\\x1a`` and read until the ``\\x1a`` terminator.
"""

from __future__ import annotations

import glob
import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from typing import Callable

try:
    from common import bundled_tools
except ImportError:
    bundled_tools = None

DEFAULT_BOARD = "board/esp32s3-builtin.cfg"
TARGET_NAME = "esp32s3.cpu0"
JTAG_FLASH_CAPABILITIES = ["flash.program", "reset"]
JTAG_DEBUG_CAPABILITIES = [
    "debug.status", "debug.halt", "debug.run", "debug.reset",
    "debug.regs", "debug.mem",
    "debug.step", "debug.bp", "debug.elf", "debug.source",
    "debug.stack", "debug.locals", "debug.disasm",
    "debug.functions", "debug.callgraph", "debug.eval",
]
JTAG_CAPABILITIES = JTAG_FLASH_CAPABILITIES + JTAG_DEBUG_CAPABILITIES

_REGISTER_NAMES = (
    "pc ps a0 a1 a2 a3 a4 a5 a6 a7 a8 a9 a10 a11 a12 a13 a14 a15 "
    "sar exccause excvaddr epc1 epc2 epc3 epc4 epc5 epc6 "
    "eps2 eps3 eps4 eps5 eps6 excsave1 excsave2 excsave3 excsave4 excsave5 excsave6 "
    "vecbase ccount"
)


class OpenOcdError(RuntimeError):
    """Error with an HTTP-like status consumed by the ESP API layer."""

    def __init__(self, message: str, status_code: int = 500):
        super().__init__(message)
        self.status_code = status_code


def _split_command(text: str) -> list[str]:
    if os.name == "nt":
        parts = shlex.split(text, posix=False)
        return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] == '"' else p for p in parts]
    return shlex.split(text)


def _scripts_for_exe(exe: str) -> list[str]:
    exe_dir = os.path.dirname(os.path.abspath(exe))
    return [
        os.path.join(exe_dir, "..", "share", "openocd", "scripts"),
        os.path.join(exe_dir, "..", "..", "share", "openocd", "scripts"),
    ]


def resolve_openocd() -> dict:
    """Return {"command", "exe", "scripts", "board"} or raise OpenOcdError(503)."""
    board = os.environ.get("OMNI_OPENOCD_BOARD") or DEFAULT_BOARD
    omni_scripts = os.environ.get("OMNI_OPENOCD_SCRIPTS", "").strip()
    env_scripts = os.environ.get("OPENOCD_SCRIPTS", "").strip()
    candidates: list[list[str]] = []
    override = os.environ.get("OMNI_OPENOCD", "").strip()
    if override:
        cmd = _split_command(override)
        if cmd:
            candidates.append(cmd)
    bundled_exe = bundled_tools.bundled_tool("openocd", "bin", "openocd.exe") if bundled_tools else None
    bundled_scripts = bundled_tools.bundled_dir("openocd", "share", "openocd", "scripts") if bundled_tools else None
    if bundled_exe:
        candidates.append([bundled_exe])
    idf = os.environ.get("IDF_TOOLS_PATH", "")
    if idf:
        patterns = (
            os.path.join(idf, "tools", "openocd-esp32", "*", "openocd-esp32", "bin", "openocd.exe"),
            os.path.join(idf, "tools", "openocd-esp32", "*", "openocd-esp32", "bin", "openocd"),
            os.path.join(idf, "openocd-esp32", "*", "openocd-esp32", "bin", "openocd.exe"),
        )
        found = []
        for pattern in patterns:
            found.extend(glob.glob(pattern))
        for exe in sorted(set(found), reverse=True):
            candidates.append([exe])
    which = shutil.which("openocd")
    if which:
        candidates.append([which])

    for command in candidates:
        exe = command[0]
        if not os.path.isfile(exe) and not shutil.which(exe):
            continue
        script_dirs = []
        if omni_scripts:
            script_dirs.append(omni_scripts)
        is_bundled = bool(bundled_exe) and os.path.abspath(exe).lower() == os.path.abspath(bundled_exe).lower()
        if is_bundled and bundled_scripts:
            # The bundled tools must not be steered by a stale OPENOCD_SCRIPTS
            # from the developer's IDF shell; only OMNI_OPENOCD_SCRIPTS overrides.
            script_dirs.append(bundled_scripts)
        elif env_scripts:
            script_dirs.append(env_scripts)
        script_dirs.extend(_scripts_for_exe(exe))
        for scripts in script_dirs:
            norm = os.path.abspath(scripts)
            if not os.path.isdir(norm):
                continue
            if os.path.isfile(os.path.join(norm, board)):
                return {"command": command, "exe": exe, "scripts": norm, "board": board}
        for scripts in script_dirs:
            norm = os.path.abspath(scripts)
            if os.path.isdir(norm):
                return {"command": command, "exe": exe, "scripts": norm, "board": board}
    raise OpenOcdError(
        "未找到可用的 OpenOCD（需要 openocd-esp32 与 board/esp32s3-builtin.cfg）："
        "设置 OMNI_OPENOCD / OMNI_OPENOCD_SCRIPTS，或设置 IDF_TOOLS_PATH 指向包含 "
        "tools/openocd-esp32 的 Espressif 工具目录。Windows 还需安装 Espressif WinUSB 驱动。",
        503,
    )


def availability() -> dict:
    try:
        cfg = resolve_openocd()
    except OpenOcdError as exc:
        return {"available": False, "path": None, "scripts": None, "reason": str(exc)}
    return {
        "available": True,
        "path": cfg["exe"],
        "scripts": cfg["scripts"],
        "reason": "",
    }


def _fatal_text(output: str) -> str | None:
    text = output or ""
    if "LIBUSB_ERROR_NOT_FOUND" in text or "libusb_open() failed" in text:
        return (
            "OpenOCD 无法打开 USB-JTAG 接口（libusb LIBUSB_ERROR_NOT_FOUND）："
            "Windows 需要安装 Espressif WinUSB 驱动（idf-env/驱动 INF），"
            "并确认 USB-JTAG 接口没有被其它调试器占用。"
        )
    if "could not find or open device" in text:
        return (
            "OpenOCD 未找到 ESP USB-JTAG 设备：确认已连接、驱动已安装且接口未被占用。"
        )
    return None


def map_error(output: str, returncode: int | None = None) -> OpenOcdError | None:
    """Map OpenOCD output/exit code to an actionable OpenOcdError."""
    text = output or ""
    if "LIBUSB_ERROR_NOT_FOUND" in text or "libusb_open() failed" in text:
        return OpenOcdError(_fatal_text(text) or "OpenOCD libusb 打开失败", 503)
    if "could not find or open device" in text:
        return OpenOcdError(_fatal_text(text) or "OpenOCD 未找到设备", 503)
    if returncode not in (None, 0):
        tail = text.strip()[-600:]
        return OpenOcdError(f"OpenOCD 失败（exit={returncode}）: {tail}", 500)
    return None


def _run_openocd(config: dict, commands: list[str], timeout: int,
                 runner: Callable = subprocess.run) -> tuple[subprocess.CompletedProcess, int]:
    cmd: list[str] = []
    cmd.extend(config["command"])
    cmd.extend(["-s", config["scripts"], "-f", config["board"]])
    for command in commands:
        cmd.extend(["-c", command])
    started = time.monotonic()
    try:
        result = runner(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise OpenOcdError(f"OpenOCD 操作超时（{timeout} 秒）", 504) from None
    except OSError as exc:
        raise OpenOcdError(f"无法启动 OpenOCD: {exc}", 503) from None
    return result, int((time.monotonic() - started) * 1000)


def _quote_tcl_path(path: str) -> str:
    fwd = os.path.abspath(path).replace("\\", "/")
    return "{" + fwd + "}"


def _parse_program_output(output: str) -> dict:
    erase = re.search(r"Erased\s+(\d+)\s+bytes\s+in\s+(\d+)\s+ms", output)
    wrote = re.search(r"Wrote\s+(\d+)\s+bytes\s+in\s+(\d+)\s+ms", output)
    finished = re.search(r"Programming Finished in\s+(\d+)\s+ms", output)
    verified = re.search(r"Flash verified in\s+(\d+)\s+ms", output)
    return {
        "erase_bytes": int(erase.group(1)) if erase else None,
        "erase_ms": int(erase.group(2)) if erase else None,
        "write_bytes": int(wrote.group(1)) if wrote else None,
        "program_ms": int(wrote.group(2)) if wrote else None,
        "programming_ms": int(finished.group(1)) if finished else None,
        "verify_ms": int(verified.group(1)) if verified else None,
        "verify_ok": "** Verify OK **" in output,
    }


def program(config: dict, file_path: str, offset: int = 0, verify: bool = True,
            reset: bool = True, timeout: int = 240,
            runner: Callable = subprocess.run) -> dict:
    """Flash an ESP image at a flash offset via one-shot ``program_esp``."""
    if not file_path or not os.path.isfile(file_path):
        raise OpenOcdError(f"固件文件不存在: {file_path}", 400)
    if offset < 0 or offset % 4096:
        raise OpenOcdError("ESP32-S3 Flash 偏移必须按 4096 字节对齐", 400)
    options = []
    if verify:
        options.append("verify")
    if reset:
        options.append("reset")
    # Always force the write: otherwise OpenOCD skips identical content
    # ("Existing flash content matches") and hides transfer problems.
    options.append("no_skip_loaded")
    options.append("exit")
    command = f"program_esp {_quote_tcl_path(file_path)} 0x{offset:x} {' '.join(options)}"
    result, duration_ms = _run_openocd(config, [command], timeout, runner)
    output = result.stdout or ""
    error = map_error(output, result.returncode)
    if error:
        raise error
    parsed = _parse_program_output(output)
    if verify and not parsed["verify_ok"]:
        raise OpenOcdError(
            "OpenOCD 未报告 ** Verify OK **（未能确认写入校验）: " + output.strip()[-400:],
            500,
        )
    if not parsed["write_bytes"] and "Wrote " not in output:
        raise OpenOcdError("OpenOCD 未报告写入完成: " + output.strip()[-400:], 500)
    size = os.path.getsize(file_path)
    return {
        "success": True,
        "bytes_written": size,
        "bytes_verified": size if verify else 0,
        "duration_ms": duration_ms,
        "flash_offset": offset,
        "verified": bool(verify and parsed["verify_ok"]),
        "transport": "jtag",
        "erase_ms": parsed["erase_ms"],
        "program_ms": parsed["program_ms"],
        "verify_ms": parsed["verify_ms"],
        "erase_bytes": parsed["erase_bytes"],
        "write_bytes": parsed["write_bytes"],
        "openocd": {"programming_ms": parsed["programming_ms"]},
    }


def reset_target(config: dict, *, halt: bool = True, timeout: int = 60,
                 runner: Callable = subprocess.run) -> dict:
    """Reset the target through one-shot OpenOCD (halt or run after reset)."""
    command = "reset halt" if halt else "reset run"
    result, duration_ms = _run_openocd(config, ["init", command, "shutdown"], timeout, runner)
    output = result.stdout or ""
    error = map_error(output, result.returncode)
    if error:
        raise error
    return {
        "success": True,
        "duration_ms": duration_ms,
        "transport": "jtag",
        "state": "halted" if halt else "running",
        "halted": halt,
    }


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class OpenOcdSession:
    """One long-lived OpenOCD session per ESP device for debug operations."""

    def __init__(self, config: dict, uid: str, *,
                 popen: Callable = subprocess.Popen,
                 startup_timeout: float = 20.0,
                 rpc_timeout: float = 5.0):
        self.config = config
        self.uid = uid
        self._popen = popen
        self._startup_timeout = startup_timeout
        self._rpc_timeout = rpc_timeout
        self._process = None
        self._reader = None
        self._log: deque[str] = deque(maxlen=400)
        self._log_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self.gdb_port = 0
        self.tcl_port = 0

    # ── lifecycle ────────────────────────────────────────────
    def start(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self.gdb_port = _free_port()
        self.tcl_port = _free_port()
        cmd = [
            *self.config["command"],
            "-s", self.config["scripts"],
            "-f", self.config["board"],
            "-c", f"gdb port {self.gdb_port}",
            "-c", f"tcl port {self.tcl_port}",
            "-c", "telnet port disabled",
        ]
        try:
            self._process = self._popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
            )
        except OSError as exc:
            raise OpenOcdError(f"无法启动 OpenOCD: {exc}", 503) from None
        self._reader = threading.Thread(
            target=self._read_output, name=f"openocd-{self.uid}", daemon=True)
        self._reader.start()
        deadline = time.monotonic() + self._startup_timeout
        last_error = ""
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                tail = self.tail_log()
                break
            try:
                state = self._rpc(f"{TARGET_NAME} curstate", timeout=0.5).strip()
                if state in ("running", "halted"):
                    return
                last_error = state
            except OpenOcdError as exc:
                last_error = str(exc)
            time.sleep(0.15)
        tail = self.tail_log()
        self.stop()
        raise OpenOcdError(
            "OpenOCD 调试会话启动失败"
            + (f"（{last_error}）" if last_error else "")
            + (f": {tail[-500:]}" if tail else ""),
            503 if ("LIBUSB_ERROR" in tail or "Device found" not in tail) else 500,
        )

    def is_alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _read_output(self) -> None:
        proc = self._process
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                with self._log_lock:
                    self._log.append(line.rstrip("\r\n"))
        except Exception:
            pass

    def tail_log(self, lines: int = 20) -> str:
        with self._log_lock:
            return "\n".join(list(self._log)[-lines:])

    def stop(self) -> None:
        proc = self._process
        if proc is None:
            return
        if proc.poll() is None:
            try:
                # Ask OpenOCD to shut down gracefully so it releases the USB-JTAG
                # interface cleanly; TerminateProcess can leave the interface in a
                # state where the next init reports "IN buffer overflow".
                try:
                    self._rpc("shutdown", timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    proc.wait(timeout=4)
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._process = None
        self._reader = None

    # ── TCL RPC ──────────────────────────────────────────────
    def _rpc(self, command: str, timeout: float | None = None) -> str:
        if self._process is None:
            raise OpenOcdError("OpenOCD 调试会话未启动", 409)
        timeout = self._rpc_timeout if timeout is None else timeout
        with self._rpc_lock:
            try:
                sock = socket.create_connection(("127.0.0.1", self.tcl_port), timeout=2.0)
            except OSError as exc:
                raise OpenOcdError(f"无法连接 OpenOCD TCL 端口 {self.tcl_port}: {exc}", 503) from None
            try:
                sock.settimeout(timeout)
                sock.sendall((command + "\x1a").encode("utf-8"))
                data = b""
                while b"\x1a" not in data:
                    chunk = sock.recv(8192)
                    if not chunk:
                        break
                    data += chunk
            except (socket.timeout, TimeoutError):
                raise OpenOcdError(f"OpenOCD TCL 命令超时: {command}", 504) from None
            except OSError as exc:
                raise OpenOcdError(f"OpenOCD TCL 通信失败: {exc}", 503) from None
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
        text = data.split(b"\x1a", 1)[0].decode("utf-8", "replace")
        if "invalid command name" in text or "unknown register" in text:
            raise OpenOcdError(f"OpenOCD 命令失败: {text.strip()[-400:]}", 500)
        return text

    def _ensure_halted(self) -> None:
        state = self.state()
        if state != "halted":
            raise OpenOcdError("目标正在运行；请先执行 halt 再访问寄存器/内存", 409)

    # ── operations ───────────────────────────────────────────
    def state(self) -> str:
        out = self._rpc(f"{TARGET_NAME} curstate").strip()
        if out not in ("halted", "running"):
            if self._process is not None and self._process.poll() is not None:
                raise OpenOcdError(
                    f"OpenOCD 会话已退出: {self.tail_log()[-400:]}", 503)
            raise OpenOcdError(f"OpenOCD 返回未知目标状态: {out[:200]}", 500)
        return out

    def status(self) -> dict:
        state = self.state()
        pc = None
        debugcause = None
        debug_reason = None
        if state == "halted":
            try:
                pc = self._register_value("pc")
            except OpenOcdError:
                pc = None
            try:
                debugcause = self.debug_cause()
            except OpenOcdError:
                debugcause = None
            try:
                debug_reason = self.debug_reason()
            except OpenOcdError:
                debug_reason = None
        return {
            "success": True,
            "connected": True,
            "state": state,
            "halted": state == "halted",
            "pc": pc,
            "debugcause": debugcause,
            "debug_reason": debug_reason,
            "gdb_port": self.gdb_port,
            "tcl_port": self.tcl_port,
            "transport": "jtag",
        }

    def halt(self) -> dict:
        self._rpc("halt")
        return self.status()

    def resume(self) -> dict:
        self._rpc("resume")
        return self.status()

    def reset(self, mode: str = "halt") -> dict:
        if mode not in ("halt", "run"):
            raise OpenOcdError(f"ESP 调试复位不支持模式: {mode}（支持 halt / run）", 501)
        self._rpc(f"reset {mode}")
        return self.status()

    def step(self) -> dict:
        """Execute one Xtensa instruction and return the halted state."""
        self._ensure_halted()
        self._rpc("step")
        return self.status()

    def add_breakpoint(self, address: int, length: int = 2, hardware: bool = True) -> dict:
        if address < 0:
            raise OpenOcdError("断点地址无效", 400)
        if length not in (2, 4):
            raise OpenOcdError("Xtensa 断点长度只支持 2 或 4 字节", 400)
        if not hardware:
            raise OpenOcdError("ESP 目前只支持硬件断点（--address 默认硬件断点）", 501)
        was_running = self.state() == "running"
        if was_running:
            self._rpc("halt")
        try:
            out = self._rpc(f"bp 0x{address:x} {length} hw")
            if "breakpoint set" not in out.lower():
                raise OpenOcdError(f"设置断点失败: {out.strip()[:200]}", 500)
        finally:
            if was_running:
                try:
                    self._rpc("resume")
                except OpenOcdError:
                    pass
        return {"success": True, "address": address, "length": length,
                "hardware": True, "transport": "jtag"}

    def list_breakpoints(self) -> dict:
        out = self._rpc("bp")
        breakpoints = []
        for line in out.splitlines():
            match = re.search(r"addr=0x([0-9a-fA-F]+),\s*len=0x([0-9a-fA-F]+)", line)
            if not match:
                continue
            breakpoints.append({
                "address": int(match.group(1), 16),
                "length": int(match.group(2), 16),
                "hardware": "hardware" in line.lower() or "hw" in line.lower(),
                "text": line.strip(),
            })
        return {"success": True, "breakpoints": breakpoints, "transport": "jtag"}

    def remove_breakpoint(self, address: int) -> dict:
        if address < 0:
            raise OpenOcdError("断点地址无效", 400)
        was_running = self.state() == "running"
        if was_running:
            self._rpc("halt")
        try:
            self._rpc(f"rbp 0x{address:x}")
        finally:
            if was_running:
                try:
                    self._rpc("resume")
                except OpenOcdError:
                    pass
        return {"success": True, "address": address, "transport": "jtag"}

    def clear_breakpoints(self) -> dict:
        was_running = self.state() == "running"
        if was_running:
            self._rpc("halt")
        try:
            self._rpc("rbp all")
        finally:
            if was_running:
                try:
                    self._rpc("resume")
                except OpenOcdError:
                    pass
        return {"success": True, "transport": "jtag"}

    def _register_value(self, name: str) -> int:
        out = self._rpc(f"{TARGET_NAME} get_reg -force {{{name}}}").strip()
        match = re.search(r"0x[0-9a-fA-F]+|\b\d+\b", out)
        if not match:
            raise OpenOcdError(f"读取寄存器 {name} 失败: {out[:200]}", 500)
        return int(match.group(0), 0)

    def debug_cause(self) -> int | None:
        out = self._rpc(f"{TARGET_NAME} get_reg -force {{debugcause}}").strip()
        match = re.search(r"0x[0-9a-fA-F]+", out)
        return int(match.group(0), 16) if match else None

    def debug_reason(self) -> str | None:
        out = self._rpc(f"{TARGET_NAME} debug_reason").strip()
        return out or None

    def registers(self) -> dict:
        self._ensure_halted()
        out = self._rpc(f"{TARGET_NAME} get_reg -force {{{_REGISTER_NAMES}}}")
        registers = []
        for line in out.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1].lower().startswith("0x"):
                try:
                    value = int(parts[1], 16)
                except ValueError:
                    continue
                registers.append({
                    "name": parts[0],
                    "value": value,
                    "group": "Xtensa",
                    "description": "",
                })
        if not registers:
            raise OpenOcdError(f"OpenOCD 未返回寄存器: {out[:200]}", 500)
        return {"success": True, "registers": registers, "transport": "jtag"}

    def read_memory(self, address: int, size: int, width: int = 8) -> dict:
        if width not in (8, 16, 32, 64):
            raise OpenOcdError("位宽只支持 8/16/32/64", 400)
        if size <= 0 or size % (width // 8) or size > 4096:
            raise OpenOcdError("读取大小必须为位宽整数倍且 1..4096 字节", 400)
        if address < 0:
            raise OpenOcdError("地址无效", 400)
        self._ensure_halted()
        count = size // (width // 8)
        out = self._rpc(f"{TARGET_NAME} read_memory 0x{address:x} {width} {count}")
        tokens = out.split()
        if len(tokens) < count:
            raise OpenOcdError(f"OpenOCD 只返回 {len(tokens)}/{count} 个字: {out[:200]}", 500)
        data = bytearray()
        for token in tokens[:count]:
            try:
                value = int(token, 0)
            except ValueError:
                raise OpenOcdError(f"无法解析内存值: {token!r}", 500) from None
            data.extend(value.to_bytes(width // 8, "little"))
        return {
            "success": True,
            "address": address,
            "length": len(data),
            "width": width,
            "data_hex": data.hex(),
            "transport": "jtag",
        }

    def write_memory(self, address: int, width: int, values: list[int]) -> dict:
        if width not in (8, 16, 32, 64):
            raise OpenOcdError("位宽只支持 8/16/32/64", 400)
        if not values:
            raise OpenOcdError("写入数据不能为空", 400)
        limit = 1 << width
        if any(v < 0 or v >= limit for v in values):
            raise OpenOcdError(f"写入值超出 {width} 位范围", 400)
        if address < 0:
            raise OpenOcdError("地址无效", 400)
        self._ensure_halted()
        tcl_values = " ".join(f"0x{v:x}" for v in values)
        self._rpc(f"{TARGET_NAME} write_memory 0x{address:x} {width} {{{tcl_values}}}")
        # Read back: OpenOCD may log errors without raising; verify gives real proof.
        expected = bytearray()
        for value in values:
            expected.extend(value.to_bytes(width // 8, "little"))
        readback = self.read_memory(address, len(expected), width=8)
        if bytes.fromhex(readback["data_hex"]) != bytes(expected):
            raise OpenOcdError("内存写入回读校验不一致", 500)
        return {
            "success": True,
            "address": address,
            "width": width,
            "written": len(values),
            "transport": "jtag",
        }
