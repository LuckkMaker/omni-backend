"""Unit tests for ESP32-S3 USB Serial/JTAG channel and esptool backend."""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ESP_DIR = Path(__file__).resolve().parents[1]
if str(ESP_DIR) not in sys.path:
    sys.path.insert(0, str(ESP_DIR))
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.esp_backend import (  # noqa: E402
    ESP_CAPABILITIES, ESP_KIND, EspError, EspSerialJtagBackend, scan_channels,
)
from common import com_lease  # noqa: E402
from unittest import mock  # noqa: E402


class _Port:
    def __init__(self, device="COM23", mi="MI_00", vid=0x303A, pid=0x1001):
        self.device = device
        self.hwid = f"USB VID:PID={vid:04X}:{pid:04X} SER=ABC LOCATION=1-3:x.0 {mi}"
        self.vid = vid
        self.pid = pid
        self.serial_number = "ABC"
        self.description = "USB 串行设备"


class _Runner:
    def __init__(self, returncode=0, output="", read_data=b"\x01\x02\x03"):
        self.calls = []
        self.returncode = returncode
        self.output = output
        self.read_data = read_data

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        if "read-flash" in command:
            with open(command[-1], "wb") as fh:
                fh.write(self.read_data)
        return subprocess.CompletedProcess(command, self.returncode, self.output)


class EspChannelTest(unittest.TestCase):
    def test_scan_selects_cdc_mi00_only(self):
        channels = scan_channels([_Port(), _Port(device="COM24", mi="MI_02"),
                                  _Port(device="COM25", vid=0x1234)])
        self.assertEqual(len(channels), 1)
        channel = channels[0]
        self.assertEqual(channel["uid"], "esp-usb-jtag:com23")
        self.assertEqual(channel["kind"], ESP_KIND)
        self.assertEqual(channel["port"], "COM23")
        self.assertEqual(channel["chip"], "esp32s3")
        self.assertEqual(channel["capabilities"], ESP_CAPABILITIES)

    def test_resolve_by_port_and_uid(self):
        backend = EspSerialJtagBackend(
            channel_provider=lambda: scan_channels([_Port()]),
            esptool_provider=lambda: ["esptool-mock"],
        )
        self.assertEqual(backend.resolve_channel(port="com23")["port"], "COM23")
        self.assertEqual(backend.resolve_channel(uid="esp-usb-jtag:com23")["port"], "COM23")
        with self.assertRaises(EspError) as ctx:
            backend.resolve_channel(port="COM99")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_resolve_esptool_supports_eim_tools_python_layout(self):
        with tempfile.TemporaryDirectory(prefix="omni-esp-eim-") as tmp:
            scripts = "Scripts" if os.name == "nt" else "bin"
            exe = "esptool.exe" if os.name == "nt" else "esptool"
            esptool = Path(tmp) / "tools" / "python" / "v6.1.1" / "venv" / scripts / exe
            esptool.parent.mkdir(parents=True)
            esptool.write_bytes(b"")
            with mock.patch.dict(os.environ, {
                "IDF_TOOLS_PATH": tmp,
                "OMNI_ESPTOOL": "",
                # 本地 dist/ 可能残留带 sidecars 的构建产物，测试必须隔离它。
                "OMNI_BUNDLED_TOOLS_DIR": os.path.join(tmp, "no-bundled-tools"),
            }):
                with mock.patch("core.esp_backend.shutil.which", return_value=None):
                    self.assertEqual(EspSerialJtagBackend._resolve_esptool(), [str(esptool)])


class EspBackendOperationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="omni-esp-test-")
        self.addCleanup(self.temp.cleanup)
        self.firmware = os.path.join(self.temp.name, "app.bin")
        with open(self.firmware, "wb") as fh:
            fh.write(b"\xE9" + b"\x00" * 99)
        self.channels = scan_channels([_Port()])

    def _backend(self, runner=None):
        runner = runner or _Runner()
        backend = EspSerialJtagBackend(
            channel_provider=lambda: self.channels,
            runner=runner,
            esptool_provider=lambda: ["esptool-mock"],
        )
        return backend, runner

    def test_program_uses_esptool5_hyphen_command_and_offset(self):
        backend, runner = self._backend()
        result = backend.program(
            "esp-usb-jtag:com23", self.firmware, base_address=0x10000,
            verify=True, reset=True,
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["bytes_written"], 100)
        cmd = runner.calls[0]
        self.assertEqual(cmd[0], "esptool-mock")
        self.assertIn("write-flash", cmd)
        self.assertIn("-z", cmd)
        self.assertIn("default-reset", cmd)
        self.assertIn("hard-reset", cmd)
        self.assertEqual(cmd[cmd.index("write-flash") + 1:], [
            "-z", "--flash-mode", "dio", "--flash-freq", "40m",
            "--flash-size", "16MB", "0x10000", self.firmware,
        ])

    def test_program_rejects_misaligned_offset_and_missing_file(self):
        backend, _ = self._backend()
        with self.assertRaises(EspError):
            backend.program("esp-usb-jtag:com23", self.firmware, base_address=0x1001)
        with self.assertRaises(EspError):
            backend.program("esp-usb-jtag:com23", self.firmware[:-4] + ".nope")

    def test_program_no_reset(self):
        backend, runner = self._backend()
        backend.program("esp-usb-jtag:com23", self.firmware, reset=False)
        self.assertIn("no-reset", runner.calls[0])

    def test_erase_chip_and_range(self):
        backend, runner = self._backend()
        result = backend.erase("esp-usb-jtag:com23", "chip")
        self.assertTrue(result["success"])
        self.assertIn("erase-flash", runner.calls[0])
        result = backend.erase("esp-usb-jtag:com23", "range", 0x20000, 0x1000)
        self.assertEqual(result["bytes_erased"], 0x1000)
        self.assertIn("erase-region", runner.calls[1])
        with self.assertRaises(EspError):
            backend.erase("esp-usb-jtag:com23", "range", 0x1, 0x1000)

    def test_verify_and_readback(self):
        backend, runner = self._backend()
        result = backend.verify("esp-usb-jtag:com23", self.firmware, 0x0)
        self.assertEqual(result["bytes_verified"], 100)
        self.assertIn("verify-flash", runner.calls[0])
        out = os.path.join(self.temp.name, "readback.bin")
        result = backend.readback("esp-usb-jtag:com23", 0x1000, 3, out)
        self.assertEqual(result["bytes_read"], 3)
        self.assertEqual(base64.b64decode(result["base64_data"]), b"\x01\x02\x03")
        self.assertEqual(Path(out).read_bytes(), b"\x01\x02\x03")
        self.assertIn("read-flash", runner.calls[1])

    def test_reset(self):
        backend, runner = self._backend()
        self.assertTrue(backend.reset("esp-usb-jtag:com23")["success"])
        self.assertIn("hard-reset", runner.calls[0])
        self.assertIn("chip-id", runner.calls[0])

    def test_identify_parses_flash_id(self):
        output = (
            "Chip type:          ESP32-S3 (QFN56) (revision v0.2)\n"
            "Features:           Wi-Fi, BT 5 (LE), Embedded PSRAM 8MB\n"
            "Crystal frequency:  40MHz\n"
            "USB mode:           USB-Serial/JTAG\n"
            "MAC:                d8:3b:da:a0:5b:68\n"
            "Detected flash size: 16MB\n"
        )
        backend, runner = self._backend(_Runner(output=output))
        result = backend.identify("esp-usb-jtag:com23")
        self.assertTrue(result["success"])
        self.assertIn("ESP32-S3", result["chip_type"])
        self.assertEqual(result["mac"], "d8:3b:da:a0:5b:68")
        self.assertEqual(result["flash_size"], "16MB")
        self.assertIn("flash-id", runner.calls[0])

    def test_busy_port_maps_to_409(self):
        runner = _Runner(returncode=2, output="could not open port COM23: PermissionError(13, 'Access is denied.')")
        backend, _ = self._backend(runner)
        with self.assertRaises(EspError) as ctx:
            backend.program("esp-usb-jtag:com23", self.firmware)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("占用", str(ctx.exception))

    def test_missing_esptool_is_503(self):
        backend = EspSerialJtagBackend(
            channel_provider=lambda: self.channels, runner=_Runner(),
            esptool_provider=lambda: [],
        )
        with self.assertRaises(EspError) as ctx:
            backend.reset("esp-usb-jtag:com23")
        self.assertEqual(ctx.exception.status_code, 503)

    def test_esptool_failure_includes_stderr_tail(self):
        runner = _Runner(returncode=2, output="A fatal error occurred: invalid header")
        backend, _ = self._backend(runner)
        with self.assertRaises(EspError) as ctx:
            backend.program("esp-usb-jtag:com23", self.firmware)
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertIn("invalid header", str(ctx.exception))

    def test_shared_com_lease_blocks_esptool(self):
        with tempfile.TemporaryDirectory(prefix="omni-esp-lease-") as lease_dir:
            with mock.patch.dict(os.environ, {"OMNI_COM_LEASE_DIR": lease_dir}):
                com_lease.acquire("COM23", "bus:cli:test", "bus", "serial")
                backend, runner = self._backend()
                with self.assertRaises(EspError) as ctx:
                    backend.program("esp-usb-jtag:com23", self.firmware)
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertIn("占用", str(ctx.exception))
                self.assertEqual(runner.calls, [])
                com_lease.release("COM23")


if __name__ == "__main__":
    unittest.main()
