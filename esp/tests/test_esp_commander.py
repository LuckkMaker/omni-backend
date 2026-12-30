"""Offline tests for the ESP Commander adapter (allow-list + output mapping)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ESP_DIR = Path(__file__).resolve().parents[1]
if str(ESP_DIR) not in sys.path:
    sys.path.insert(0, str(ESP_DIR))

from core import openocd_runner as ocd  # noqa: E402
from core.commander_backend import (  # noqa: E402
    COMMAND_DEFS, EspCommanderBackend,
)
from core.esp_backend import EspError  # noqa: E402


UID = "esp-usb-jtag:com15"


class _FakeJtag:
    def __init__(self):
        self.calls = []
        self.fail = {}
        self.registers = [
            {"name": "pc", "value": 0x40374B24},
            {"name": "ps", "value": 0x00060025},
        ]
        self.status = {
            "success": True, "connected": True, "state": "halted",
            "halted": True, "pc": 0x40374B24, "debugcause": 2,
            "debug_reason": "breakpoint", "transport": "jtag",
        }

    def _call(self, name, *args):
        self.calls.append((name, args))
        if name in self.fail:
            raise self.fail[name]

    def debug_status(self, uid):
        self._call("debug_status", uid)
        return dict(self.status)

    def debug_halt(self, uid):
        self._call("debug_halt", uid)
        return dict(self.status)

    def debug_run(self, uid):
        self._call("debug_run", uid)
        return {**self.status, "state": "running", "halted": False,
                "recovered": True, "recovery_action": "session_reset"}

    def debug_step(self, uid, mode="into"):
        self._call("debug_step", uid, mode)
        return {**self.status, "pc": 0x40374B51}

    def debug_reset(self, uid, mode="halt"):
        self._call("debug_reset", uid, mode)
        return {**self.status, "state": "running" if mode == "run" else "halted",
                "halted": mode != "run"}

    def debug_stop(self, uid):
        self._call("debug_stop", uid)
        return {"success": True, "stopped": True, "uid": uid}

    def debug_regs(self, uid):
        self._call("debug_regs", uid)
        return {"success": True, "registers": [dict(r) for r in self.registers]}

    def debug_mem_read(self, uid, address, size, width=8):
        self._call("debug_mem_read", uid, address, size, width)
        words = [0x11223344 + i for i in range(size // 4)]
        raw = bytearray()
        for word in words:
            raw.extend(word.to_bytes(4, "little"))
        return {"success": True, "address": address, "length": size,
                "width": width, "data_hex": raw.hex()}

    def debug_mem_write(self, uid, address, width, values):
        self._call("debug_mem_write", uid, address, width, list(values))
        return {"success": True, "address": address, "width": width,
                "written": len(values)}

    def debug_bp_list(self, uid):
        self._call("debug_bp_list", uid)
        return {"success": True, "breakpoints": [
            {"address": 0x42000000, "length": 2, "hardware": True},
        ]}

    def debug_bp_add(self, uid, address, length=2, hardware=True):
        self._call("debug_bp_add", uid, address, length, hardware)
        return {"success": True, "address": address, "length": length,
                "hardware": hardware}

    def debug_bp_remove(self, uid, address):
        self._call("debug_bp_remove", uid, address)
        return {"success": True, "address": address}

    def debug_bp_clear(self, uid):
        self._call("debug_bp_clear", uid)
        return {"success": True, "cleared": True}

    def debug_disasm(self, uid, address, length=64, max_instructions=32):
        self._call("debug_disasm", uid, address, length, max_instructions)
        return {"success": True, "rows": [
            {"address": address, "bytes": "006136", "mnemonic": "entry", "op_str": "a1, 48"},
            {"address": address + 3, "bytes": "201110", "mnemonic": "or", "op_str": "a1, a1, a1"},
        ]}

    def debug_stack(self, uid, with_locals=False):
        self._call("debug_stack", uid, with_locals)
        return {"success": True, "frames": [
            {"index": 0, "address": 0x40374B24, "function": "timebase_delay_ms",
             "file": "D:/x/main.c", "line": 53},
            {"index": 1, "address": 0x40374C00, "function": "main",
             "file": "D:/x/main.c", "line": 100},
        ]}

    def debug_locals(self, uid):
        self._call("debug_locals", uid)
        return {"success": True, "locals": {"signature": "", "ret": "", "variables": [
            {"name": "start", "value": "9670", "is_param": False},
            {"name": "ms", "value": "10", "is_param": True},
        ]}}

    def elf_load(self, uid, path):
        self._call("elf_load", uid, path)
        return {"success": True, "path": path, "loaded": True, "function_count": 12}

    def elf_info(self, uid):
        self._call("elf_info", uid)
        return {"success": True, "loaded": True, "path": "C:/fw/app.elf", "source_files": ["main.c"]}


class EspCommanderTest(unittest.TestCase):
    def setUp(self):
        self.jtag = _FakeJtag()
        self.commander = EspCommanderBackend(self.jtag)

    def run_ok(self, command):
        result = self.commander.execute(UID, command)
        self.assertTrue(result["success"], result)
        self.assertIsNone(result["error"])
        self.assertEqual(result["command"], command)
        return result["output"]

    def run_fail(self, command, fragment=None):
        before = len(self.jtag.calls)
        result = self.commander.execute(UID, command)
        self.assertFalse(result["success"], result)
        self.assertTrue(result["error"])
        if fragment:
            self.assertIn(fragment, result["error"])
        return result, len(self.jtag.calls) - before

    def test_catalog_has_openocd_and_gdb_backed_commands(self):
        names = {item["name"] for item in COMMAND_DEFS}
        for name in ("status", "halt", "resume", "step", "reset", "stop", "reg",
                     "mdw", "mww", "bp", "rbp", "disasm", "stack", "locals", "elf", "help"):
            self.assertIn(name, names)
        resume = next(item for item in COMMAND_DEFS if item["name"] == "resume")
        self.assertEqual(set(resume["aliases"]), {"continue", "c"})
        stack = next(item for item in COMMAND_DEFS if item["name"] == "stack")
        self.assertEqual(set(stack["aliases"]), {"backtrace", "bt"})
        reg = next(item for item in COMMAND_DEFS if item["name"] == "reg")
        self.assertIn("info registers", reg["aliases"])
        for item in COMMAND_DEFS:
            self.assertTrue(item["usage"])
            self.assertTrue(item["examples"])
        # uid is accepted for ARM API symmetry, but catalog is static and safely copied.
        copy_a = self.commander.get_commands(UID)
        copy_a[0]["name"] = "changed"
        self.assertNotEqual(copy_a[0]["name"], self.commander.get_commands()[0]["name"])

    def test_capabilities_declare_all_commander_families(self):
        for cap in ("debug.status", "debug.halt", "debug.run", "debug.reset",
                    "debug.regs", "debug.mem", "debug.step", "debug.bp",
                    "debug.elf", "debug.source", "debug.stack", "debug.locals",
                    "debug.disasm"):
            self.assertIn(cap, ocd.JTAG_CAPABILITIES)

    def test_openocd_control_commands(self):
        self.assertIn("halted", self.run_ok("halt"))
        self.assertIn("running", self.run_ok("resume"))
        self.assertIn("已自动恢复", self.run_ok("continue"))
        self.assertIn("已自动恢复", self.run_ok("c"))
        self.assertIn("PC: 0x40374B51", self.run_ok("step"))
        self.assertIn("halted", self.run_ok("reset halt"))
        self.assertIn("running", self.run_ok("reset run"))
        self.assertEqual(self.run_ok("stop"), "调试会话已停止")
        self.assertEqual(self.jtag.calls[-1][0], "debug_stop")

    def test_monitor_prefix_only_for_openocd_commands(self):
        self.assertIn("halted", self.run_ok("mon halt"))
        self.assertIn("running", self.run_ok("monitor resume"))
        self.assertIn("0x3FC88000: 0x11223344", self.run_ok("mon mdw 0x3FC88000 1"))
        _, call_count = self.run_fail("monitor help", "仅支持 OpenOCD")
        self.assertEqual(call_count, 0)
        _, call_count = self.run_fail("mon exec calc", "仅支持 OpenOCD")
        self.assertEqual(call_count, 0)

    def test_gdb_style_aliases(self):
        self.assertIn("timebase_delay_ms", self.run_ok("bt"))
        self.assertIn("timebase_delay_ms", self.run_ok("backtrace"))
        self.assertIn("pc", self.run_ok("info registers pc"))
        self.assertIn("start", self.run_ok("info locals"))
        self.assertIn("entry", self.run_ok("disassemble 0x42000000 16 2"))

    def test_registers_and_memory(self):
        out = self.run_ok("reg")
        self.assertIn("pc", out)
        self.assertIn("0x40374B24", out)
        out = self.run_ok("reg ps")
        self.assertIn("0x00060025", out)
        self.assertNotIn("0x40374B24", out)
        _, call_count = self.run_fail("reg not_a_register", "未知寄存器")
        self.assertEqual(call_count, 1)  # debug_regs is read; no exception path
        out = self.run_ok("mdw 0x3FC88000 2")
        self.assertIn("0x3FC88000: 0x11223344", out)
        self.assertIn("0x3FC88004: 0x11223345", out)
        self.run_ok("mww 0x3FC88000 0x12345678 2")
        self.assertIn(("debug_mem_write", (UID, 0x3FC88000, 32, [0x12345678, 2])),
                      self.jtag.calls)
        self.run_fail("mdw 0x3FC88000 0", "大于 0")
        self.run_fail("mdw 0x3FC88000 not-a-number", "字数")
        self.run_fail("mww 0x3FC88000 0x100000000", "写入值")

    def test_breakpoints_and_gdb_backed_output(self):
        self.assertIn("0x42000000", self.run_ok("bp"))
        self.assertIn("已设置 hardware 断点", self.run_ok("bp 0x42000000 2 hw"))
        self.run_ok("rbp 0x42000000")
        self.assertEqual(self.run_ok("rbp all"), "已清除全部断点")
        out = self.run_ok("disasm 0x42000000 32 8")
        self.assertIn("0x42000000:", out)
        self.assertIn("entry a1, 48", out)
        out = self.run_ok("stack")
        self.assertIn("#0 0x40374B24 in timebase_delay_ms at D:/x/main.c:53", out)
        out = self.run_ok("stack --locals")
        self.assertIn("当前帧局部变量:", out)
        self.assertIn("start = 9670", out)
        out = self.run_ok("locals")
        self.assertIn("ms = 10（形参）", out)
        self.run_ok('elf load "C:\\fw\\app with space.elf"')
        self.assertIn(("elf_load", (UID, "C:\\fw\\app with space.elf")), self.jtag.calls)
        self.assertIn("C:/fw/app.elf", self.run_ok("elf info"))

    def test_help_is_local_and_lists_aliases(self):
        out = self.run_ok("help")
        self.assertIn("[运行控制]", out)
        self.assertIn("resume", out)
        self.assertIn("monitor/mon", out)
        out = self.run_ok("help resume")
        self.assertIn("continue, c", out)
        out = self.run_ok("help info registers")
        self.assertIn("命令: reg", out)
        self.run_ok("help stop")
        self.assertEqual(len(self.jtag.calls), 0)
        self.run_fail("help no-such-command", "未知命令")

    def test_dangerous_or_unknown_commands_never_reach_backend(self):
        for command in (
            "exec calc", "source script.tcl", "shutdown", "halt; shutdown",
            "halt\nshutdown", "bp 0x42000000 2 hw; shutdown", '"unterminated',
            "unknown", "list", "step over", "reset break-symbol",
        ):
            with self.subTest(command=command):
                _, call_count = self.run_fail(command)
                self.assertEqual(call_count, 0)

    def test_backend_errors_are_preserved_as_command_result(self):
        self.jtag.fail["debug_halt"] = EspError(
            "目标 esp-usb-jtag:com15 正被另一个会话占用 (409)", 409)
        result = self.commander.execute(UID, "halt")
        self.assertFalse(result["success"])
        self.assertEqual(result["output"], "")
        self.assertEqual(result["error"], "目标 esp-usb-jtag:com15 正被另一个会话占用 (409)")
        self.assertEqual(result["command"], "halt")

    def test_empty_command_is_rejected_locally(self):
        result = self.commander.execute(UID, "   ")
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "空命令")
        self.assertEqual(self.jtag.calls, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
