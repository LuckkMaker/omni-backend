"""ESP32-S3 USB Serial/JTAG channel discovery and esptool operations."""

from __future__ import annotations

import base64
import glob
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable

try:
    from common import com_lease, target_lease, bundled_tools
except ImportError:  # direct esp/tests imports put only esp/ on sys.path
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from common import com_lease, target_lease, bundled_tools

from . import openocd_runner as _openocd


ESP_VID = 0x303A
ESP_PID = 0x1001
ESP_KIND = "esp-usb-serial-jtag"
ESP_CAPABILITIES = [
    "flash.program", "flash.erase", "flash.verify", "flash.readback",
    "reset", "serial-console",
]
ESP_CHIP = "esp32s3"
DEFAULT_FLASH_MODE = "dio"
DEFAULT_FLASH_FREQ = "40m"
DEFAULT_FLASH_SIZE = "16MB"


class EspError(Exception):
    """An error with an HTTP status intended for the API layer."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class _Operation:
    result: subprocess.CompletedProcess
    duration_ms: int
    output: str = ""
    extra: dict = field(default_factory=dict)


def _default_ports() -> Iterable:
    from serial.tools import list_ports

    return list_ports.comports()


def scan_channels(ports: Iterable | None = None) -> list[dict]:
    """Return ESP32-S3 USB Serial/JTAG CDC channels (MI_00 only)."""
    channels: list[dict] = []
    try:
        source = list(ports) if ports is not None else _default_ports()
    except Exception:
        source = []
    for port in source:
        hwid = str(getattr(port, "hwid", "") or "")
        if getattr(port, "vid", None) != ESP_VID or getattr(port, "pid", None) != ESP_PID:
            continue
        # Windows usually exposes only MI_00 as a COM port and omits MI_xx from
        # hwid; when a hub reports interfaces, keep the CDC one only.
        if "MI_" in hwid.upper() and "MI_00" not in hwid.upper():
            continue
        port_name = str(port.device)
        uid = f"esp-usb-jtag:{port_name.lower()}"
        serial = getattr(port, "serial_number", None) or ""
        channels.append({
            "uid": uid,
            "kind": ESP_KIND,
            "capabilities": list(ESP_CAPABILITIES),
            "port": port_name,
            "chip": ESP_CHIP,
            "vendor": "Espressif",
            "product": str(getattr(port, "description", "") or "USB Serial/JTAG"),
            "vid": ESP_VID,
            "pid": ESP_PID,
            "serial": serial,
            "display_name": f"ESP32-S3 USB Serial/JTAG ({port_name})",
            "state": "connected",
            "is_esp": True,
        })
    return channels


def _is_busy_error(text: str) -> bool:
    lowered = (text or "").lower()
    return any(word in lowered for word in (
        "port is busy", "could not open port", "access is denied", "permission denied",
        "拒绝访问", "被占用", "port is in use", "serial port busy",
    ))


class EspSerialJtagBackend:
    """Isolated esptool backend; pyOCD and the ARM path are untouched."""

    def __init__(self, channel_provider: Callable[[], list[dict]] = scan_channels,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                 esptool_provider: Callable[[], list[str]] | None = None):
        self._channel_provider = channel_provider
        self._runner = runner
        self._esptool_provider = esptool_provider or self._resolve_esptool
        self._busy: set[str] = set()
        self._busy_guard = threading.Lock()

    @staticmethod
    def _resolve_esptool() -> list[str]:
        override = os.environ.get("OMNI_ESPTOOL", "").strip()
        if override:
            # Keep Windows backslashes while still honoring quoted paths with
            # spaces, e.g. OMNI_ESPTOOL="C:\...\python.exe -B -m esptool".
            if os.name == "nt":
                command = shlex.split(override, posix=False)
                command = [
                    part[1:-1] if len(part) >= 2 and part[0] == part[-1] == '"' else part
                    for part in command
                ]
            else:
                command = shlex.split(override)
            if len(command) == 1 and not os.path.isfile(command[0]):
                found = shutil.which(command[0])
                if found:
                    return [found]
            return command
        bundled = bundled_tools.bundled_tool("esptool", "esptool.exe")
        if bundled:
            return [bundled]
        found = shutil.which("esptool")
        if found:
            return [found]
        idf_tools = os.environ.get("IDF_TOOLS_PATH", "")
        if idf_tools:
            patterns = (
                os.path.join(idf_tools, "python_env", "*", "Scripts", "esptool.exe"),
                os.path.join(idf_tools, "python_env", "*", "bin", "esptool"),
                # ESP-IDF 6.x EIM layout: tools/python/<idf-version>/venv/...
                os.path.join(idf_tools, "tools", "python", "*", "venv", "Scripts", "esptool.exe"),
                os.path.join(idf_tools, "tools", "python", "*", "venv", "bin", "esptool"),
            )
            for pattern in patterns:
                candidates = sorted(glob.glob(pattern), reverse=True)
                if candidates:
                    return [candidates[0]]
        return []

    def list_channels(self) -> list[dict]:
        channels = self._channel_provider()
        availability = _openocd.availability()
        jtag_caps = list(_openocd.JTAG_CAPABILITIES) if availability["available"] else []
        result = []
        for channel in channels:
            item = dict(channel)
            base_caps = list(channel.get("capabilities") or ESP_CAPABILITIES)
            union = list(base_caps)
            for cap in jtag_caps:
                if cap not in union:
                    union.append(cap)
            item["capabilities"] = union
            item["transports"] = [
                {
                    "kind": "cdc",
                    "port": channel.get("port"),
                    "default": True,
                    "capabilities": base_caps,
                },
                {
                    "kind": "usb-jtag",
                    "available": bool(availability["available"]),
                    "board": "esp32s3-builtin",
                    "capabilities": jtag_caps,
                    "reason": availability.get("reason") or "",
                },
            ]
            result.append(item)
        return result

    def get_channel(self, uid: str) -> dict:
        for channel in self.list_channels():
            if channel.get("uid") == uid:
                return channel
        raise EspError(f"未找到 ESP USB Serial/JTAG 通道: {uid}", 404)

    def resolve_channel(self, uid: str | None = None, port: str | None = None) -> dict:
        channels = self.list_channels()
        if port:
            for channel in channels:
                if str(channel.get("port", "")).lower() == port.lower():
                    return channel
            raise EspError(
                f"未找到 ESP USB Serial/JTAG 串口 {port}（请确认 VID=303A PID=1001 MI_00）",
                404,
            )
        if uid:
            for channel in channels:
                if channel.get("uid") == uid:
                    return channel
            raise EspError(f"未找到 ESP 通道: {uid}", 404)
        if len(channels) == 1:
            return channels[0]
        if not channels:
            raise EspError("未发现 ESP USB Serial/JTAG 通道", 404)
        raise EspError("发现多个 ESP 通道，请指定 --port 或 --uid", 409)

    @staticmethod
    def _flash_options(channel: dict, req: dict) -> list[str]:
        return [
            "--chip", str(req.get("chip") or channel.get("chip") or ESP_CHIP),
            "--port", str(channel["port"]),
            "--before", "default-reset",
        ]

    @staticmethod
    def _flash_args(req: dict) -> list[str]:
        return [
            "--flash-mode", str(req.get("flash_mode") or DEFAULT_FLASH_MODE),
            "--flash-freq", str(req.get("flash_freq") or DEFAULT_FLASH_FREQ),
            "--flash-size", str(req.get("flash_size") or DEFAULT_FLASH_SIZE),
        ]

    def _run(self, uid: str, args: list[str], timeout: int = 180) -> _Operation:
        with self._busy_guard:
            if uid in self._busy:
                raise EspError("该 ESP 通道已有烧录/校验操作正在进行", 409)
            self._busy.add(uid)
        esptool = self._esptool_provider()
        if not esptool:
            with self._busy_guard:
                self._busy.discard(uid)
            raise EspError(
                "未找到 esptool：设置 OMNI_ESPTOOL，或安装 ESP-IDF Python 环境", 503)
        port = args[args.index("--port") + 1] if "--port" in args else ""
        lease_owner = f"esp:esp:{uid}:{os.getpid()}" if port else ""
        target_owner = f"esp:esptool:{uid}:{os.getpid()}"
        try:
            target_lease.acquire(uid, target_owner, "esp", "flash")
        except target_lease.TargetLeaseError as exc:
            owner = exc.owner or {}
            # Flashing supersedes an idle JTAG debug session, analogous to the
            # ARM flash path stopping RTT. Only our own debug lease is replaced.
            if owner.get("service") == "esp" and str(
                    owner.get("operation", "")).startswith("jtag-debug"):
                try:
                    from . import jtag_backend as _jtag_backend
                    _jtag_backend.jtag_backend.debug_stop(uid)
                    target_lease.acquire(uid, target_owner, "esp", "flash")
                except Exception as stop_exc:  # noqa: BLE001
                    with self._busy_guard:
                        self._busy.discard(uid)
                    raise EspError(
                        f"无法停止占用目标的调试会话: {stop_exc}", 409) from None
            else:
                with self._busy_guard:
                    self._busy.discard(uid)
                raise EspError(
                    f"{exc}（请先停止该目标的 JTAG 调试会话或等待其它烧录完成）", 409) from None
        if lease_owner:
            try:
                com_lease.acquire(port, lease_owner, "esp", "flash")
            except com_lease.ComLeaseError as exc:
                with self._busy_guard:
                    self._busy.discard(uid)
                target_lease.release(uid, target_owner)
                raise EspError(f"串口 {exc}（请关闭串口监视器/其它烧录工具后重试）", 409) from None
        command = [*esptool, *args]
        started = time.monotonic()
        try:
            result = self._runner(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise EspError(f"esptool 操作超时（{timeout} 秒）", 504) from None
        except OSError as exc:
            raise EspError(f"无法启动 esptool: {exc}", 503) from None
        finally:
            with self._busy_guard:
                self._busy.discard(uid)
            if lease_owner:
                com_lease.release(port, lease_owner)
            target_lease.release(uid, target_owner)
        duration_ms = int((time.monotonic() - started) * 1000)
        output = result.stdout or ""
        if result.returncode != 0:
            if _is_busy_error(output):
                raise EspError(
                    f"串口 {args[args.index('--port') + 1] if '--port' in args else ''} "
                    f"正被占用（请关闭串口监视器/其它烧录工具后重试）: "
                    f"{output.strip()[-400:]}", 409)
            raise EspError(f"esptool 失败（exit={result.returncode}）: {output.strip()[-600:]}", 500)
        return _Operation(result, duration_ms, output)

    def program(self, uid: str, file_path: str, base_address: int = 0,
                verify: bool = True, reset: bool = True, erase: str = "sector",
                req: dict | None = None) -> dict:
        channel = self.get_channel(uid)
        options = req or {}
        if not file_path or not os.path.isfile(file_path):
            raise EspError(f"固件文件不存在: {file_path}", 400)
        if base_address is None:
            base_address = int(options.get("flash_offset", 0) or 0)
        if base_address < 0 or base_address % 4096:
            raise EspError("ESP32-S3 Flash 偏移必须按 4096 字节对齐", 400)
        size = os.path.getsize(file_path)
        args = [
            *self._flash_options(channel, options),
            "--after", "hard-reset" if reset else "no-reset",
            "write-flash", "-z", *self._flash_args(options),
            *(["--erase-all"] if erase == "chip" else []),
            f"0x{base_address:x}", file_path,
        ]
        op = self._run(uid, args, timeout=int(options.get("timeout", 240)))
        return {
            "success": True,
            "bytes_written": size,
            "bytes_verified": size if verify else 0,
            "duration_ms": op.duration_ms,
            "flash_offset": base_address,
            "port": channel["port"],
            "esptool": " ".join(args[:8]),
            "verified": True,
        }

    def erase(self, uid: str, erase_type: str = "chip", address: int = 0,
              size: int = 0, req: dict | None = None) -> dict:
        channel = self.get_channel(uid)
        options = req or {}
        if erase_type == "chip":
            subargs = ["erase-flash"]
            amount = int(options.get("flash_size_bytes", 16 * 1024 * 1024))
        elif erase_type in ("range", "sector_range"):
            if address % 4096 or size <= 0 or size % 4096:
                raise EspError("擦除范围必须按 4096 字节对齐，且 size > 0", 400)
            subargs = ["erase-region", f"0x{address:x}", str(size)]
            amount = size
        else:
            raise EspError(f"不支持的擦除类型: {erase_type}", 400)
        args = [
            *self._flash_options(channel, options), "--after", "hard-reset", *subargs,
        ]
        op = self._run(uid, args, timeout=int(options.get("timeout", 240)))
        return {"success": True, "bytes_erased": amount, "duration_ms": op.duration_ms,
                "port": channel["port"]}

    def verify(self, uid: str, file_path: str, base_address: int = 0,
               req: dict | None = None) -> dict:
        channel = self.get_channel(uid)
        options = req or {}
        if not file_path or not os.path.isfile(file_path):
            raise EspError(f"固件文件不存在: {file_path}", 400)
        args = [
            *self._flash_options(channel, options), "--after", "hard-reset",
            "verify-flash", *self._flash_args(options),
            f"0x{base_address:x}", file_path,
        ]
        op = self._run(uid, args, timeout=int(options.get("timeout", 180)))
        return {"success": True, "bytes_verified": os.path.getsize(file_path),
                "duration_ms": op.duration_ms, "flash_offset": base_address,
                "port": channel["port"]}

    def readback(self, uid: str, address: int, size: int, output_path: str = "",
                 req: dict | None = None) -> dict:
        channel = self.get_channel(uid)
        options = req or {}
        if size <= 0:
            raise EspError("读取大小必须大于 0", 400)
        temp_path = ""
        try:
            with tempfile.NamedTemporaryFile(prefix="omni-esp-read-", suffix=".bin",
                                             delete=False) as tmp:
                temp_path = tmp.name
            args = [
                *self._flash_options(channel, options), "--after", "hard-reset",
                "read-flash", "--flash-size", str(options.get("flash_size") or DEFAULT_FLASH_SIZE),
                f"0x{address:x}", str(size), temp_path,
            ]
            op = self._run(uid, args, timeout=int(options.get("timeout", 240)))
            with open(temp_path, "rb") as fh:
                data = fh.read()
            if output_path:
                output_path = os.path.abspath(output_path)
                with open(output_path, "wb") as fh:
                    fh.write(data)
            return {
                "success": True, "bytes_read": len(data), "base_address": address,
                "output_path": output_path, "base64_data": base64.b64encode(data).decode("ascii"),
                "duration_ms": op.duration_ms, "port": channel["port"],
            }
        finally:
            if temp_path:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    def reset(self, uid: str, run: bool = True) -> dict:
        channel = self.get_channel(uid)
        args = [
            "--chip", channel.get("chip") or ESP_CHIP, "--port", channel["port"],
            "--before", "default-reset",
            "--after", "hard-reset" if run else "no-reset", "chip-id",
        ]
        op = self._run(uid, args, timeout=60)
        return {"success": True, "duration_ms": op.duration_ms, "port": channel["port"]}

    def identify(self, uid: str) -> dict:
        channel = self.get_channel(uid)
        args = [
            "--chip", channel.get("chip") or ESP_CHIP, "--port", channel["port"],
            "--before", "default-reset", "--after", "hard-reset", "flash-id",
        ]
        op = self._run(uid, args, timeout=60)
        output = op.output

        def field(label: str) -> str:
            match = re.search(rf"(?m)^{re.escape(label)}:\s*(.+?)\s*$", output)
            return match.group(1) if match else ""

        return {
            "success": True,
            "port": channel["port"],
            "chip": channel.get("chip") or ESP_CHIP,
            "chip_type": field("Chip type"),
            "features": field("Features"),
            "crystal": field("Crystal frequency"),
            "usb_mode": field("USB mode"),
            "mac": field("MAC"),
            "flash_manufacturer": field("Manufacturer"),
            "flash_device": field("Device"),
            "flash_size": field("Detected flash size"),
            "duration_ms": op.duration_ms,
            "raw": output,
        }


esp_backend = EspSerialJtagBackend()
