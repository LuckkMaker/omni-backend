"""Offline tests for ESP USB-JTAG (OpenOCD sidecar), target lease and debug API."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ESP_DIR = Path(__file__).resolve().parents[1]
if str(ESP_DIR) not in sys.path:
    sys.path.insert(0, str(ESP_DIR))
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common import target_lease  # noqa: E402
from core import openocd_runner as ocd  # noqa: E402
from core.esp_backend import (  # noqa: E402
    ESP_CAPABILITIES, EspError, EspSerialJtagBackend, scan_channels,
)
from core.jtag_backend import EspJtagBackend  # noqa: E402


CHANNEL = {
    "uid": "esp-usb-jtag:com15",
    "kind": "esp-usb-serial-jtag",
    "capabilities": list(ESP_CAPABILITIES),
    "port": "COM15",
    "chip": "esp32s3",
    "serial": "D8:3B:DA:A0:5B:68",
    "state": "connected",
    "is_esp": True,
}

PROGRAM_OUTPUT = (
    "Info : Erased 57344 bytes in 763 ms\n"
    "Info : Wrote 57344 bytes in 1159 ms\n"
    "** Programming Finished in 2559 ms **\n"
    "** Verify OK **\n"
    "Info : Flash verified in 221 ms\n"
)


class _Result:
    def __init__(self, returncode=0, output="", command=None):
        self.returncode = returncode
        self.stdout = output
        self.stderr = ""
        self.command = command


class _Runner:
    def __init__(self, result=None, output=PROGRAM_OUTPUT):
        self.calls = []
        self.result = result
        self.output = output

    def __call__(self, command, **kwargs):
        self.calls.append(list(command))
        if self.result is not None:
            return self.result
        return _Result(0, self.output, command)


class _FakeSession:
    def __init__(self, events):
        self.events = events
        self.stopped = False
        self.sessions = []
        self.breakpoints = {}

    def start(self):
        self.events.append("start")

    def is_alive(self):
        return not self.stopped

    def stop(self):
        self.stopped = True
        self.events.append("stop")

    def status(self):
        return {"success": True, "state": "running", "halted": False, "pc": None,
                "gdb_port": 3333, "tcl_port": 6666, "transport": "jtag"}

    def state(self):
        return "halted"

    def halt(self):
        return {"success": True, "state": "halted", "halted": True, "pc": 0x40374B24}

    def resume(self):
        return {"success": True, "state": "running", "halted": False}

    def reset(self, mode):
        return {"success": True, "state": "halted" if mode == "halt" else "running",
                "halted": mode == "halt"}

    def registers(self):
        return {"success": True, "registers": [{"name": "pc", "value": 0x40374B24}]}

    def read_memory(self, address, size, width):
        return {"success": True, "address": address, "length": size,
                "data_hex": "00010203", "width": width}

    def write_memory(self, address, width, values):
        return {"success": True, "address": address, "width": width,
                "written": len(values)}

    def step(self):
        return {"success": True, "state": "halted", "halted": True, "pc": 0x40374B51}

    def add_breakpoint(self, address, length=2, hardware=True):
        self.events.append(("bp_add", address, length, hardware))
        self.breakpoints[int(address)] = (int(length), bool(hardware))
        return {"success": True, "address": address, "length": length, "hardware": hardware}

    def list_breakpoints(self):
        return {"success": True,
                "breakpoints": [{"address": address, "length": length,
                                 "hardware": hardware}
                                for address, (length, hardware) in self.breakpoints.items()]}

    def remove_breakpoint(self, address):
        self.events.append(("bp_remove", address))
        self.breakpoints.pop(int(address), None)
        return {"success": True, "address": address}

    def clear_breakpoints(self):
        self.events.append("bp_clear")
        self.breakpoints.clear()
        return {"success": True}


def _dbg_status(state="halted", pc=0x40374B53, debugcause=0x20,
                debug_reason="debug-request"):
    halted = state == "halted"
    return {"success": True, "state": state, "halted": halted,
            "pc": pc if halted else None,
            "debugcause": debugcause if halted else None,
            "debug_reason": debug_reason if halted else None,
            "gdb_port": 3333, "tcl_port": 6666, "transport": "jtag"}


class _ScriptedSession:
    def __init__(self, events, status, *, resume_states=None, reset_results=None):
        self.events = events
        self.current = dict(status)
        self.resume_states = list(resume_states or [])
        self.reset_results = dict(reset_results or {})
        self.breakpoints = {}
        self.stopped = False

    def start(self):
        self.events.append("start")

    def is_alive(self):
        return not self.stopped

    def stop(self):
        self.stopped = True
        self.events.append("stop")

    def status(self):
        return dict(self.current)

    def resume(self):
        self.events.append("resume")
        if self.resume_states:
            self.current = dict(self.resume_states.pop(0))
        return dict(self.current)

    def reset(self, mode):
        self.events.append(("reset", mode))
        results = self.reset_results.get(mode)
        if isinstance(results, list):
            self.current = dict(results.pop(0))
        elif results is not None:
            self.current = dict(results)
        return dict(self.current)

    def add_breakpoint(self, address, length=2, hardware=True):
        self.events.append(("bp_add", address, length, hardware))
        self.breakpoints[int(address)] = (int(length), bool(hardware))
        return {"success": True, "address": address, "length": length, "hardware": hardware}

    def list_breakpoints(self):
        return {"success": True,
                "breakpoints": [{"address": address, "length": length,
                                 "hardware": hardware}
                                for address, (length, hardware) in self.breakpoints.items()]}


class JtagRunnerTest(unittest.TestCase):
    def test_program_esp_command_and_parse(self):
        config = {"command": ["openocd"], "scripts": "S", "board": "board/esp32s3-builtin.cfg"}
        runner = _Runner()
        with tempfile.TemporaryDirectory(prefix="omni-jtag-bin-") as tmp:
            firmware = Path(tmp) / "app with space.bin"
            firmware.write_bytes(b"\xE9" + b"\x00" * 63)
            result = ocd.program(config, str(firmware), 0x0, verify=True, reset=True,
                                 runner=runner)
        self.assertTrue(result["success"])
        self.assertEqual(result["bytes_written"], 64)
        self.assertEqual(result["bytes_verified"], 64)
        self.assertTrue(result["verified"])
        self.assertEqual(result["transport"], "jtag")
        self.assertEqual(result["erase_ms"], 763)
        self.assertEqual(result["program_ms"], 1159)
        self.assertEqual(result["verify_ms"], 221)
        cmd = runner.calls[0]
        self.assertIn("-s", cmd)
        self.assertIn("board/esp32s3-builtin.cfg", cmd)
        self.assertIn("S", cmd)
        tcl = " ".join(cmd)
        self.assertIn("program_esp", tcl)
        self.assertIn("0x0", tcl)
        self.assertIn("verify", tcl)
        self.assertIn("reset", tcl)
        self.assertIn("no_skip_loaded", tcl)
        self.assertIn("exit", tcl)
        self.assertIn("app with space.bin", tcl)

    def test_program_missing_device_maps_to_503_with_driver_hint(self):
        config = {"command": ["openocd"], "scripts": "S", "board": "board.cfg"}
        runner = _Runner(result=_Result(1, "Error: libusb_open() failed with LIBUSB_ERROR_NOT_FOUND\n"))
        with tempfile.TemporaryDirectory() as tmp:
            firmware = Path(tmp) / "app.bin"
            firmware.write_bytes(b"\xE9")
            with self.assertRaises(ocd.OpenOcdError) as ctx:
                ocd.program(config, str(firmware), 0, runner=runner)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("WinUSB", str(ctx.exception))

    def test_program_requires_verify_ok_when_verify_requested(self):
        config = {"command": ["openocd"], "scripts": "S", "board": "board.cfg"}
        runner = _Runner(output="Info : Wrote 64 bytes in 100 ms\n** Programming Finished in 200 ms **\n")
        with tempfile.TemporaryDirectory() as tmp:
            firmware = Path(tmp) / "app.bin"
            firmware.write_bytes(b"\xE9")
            with self.assertRaises(ocd.OpenOcdError) as ctx:
                ocd.program(config, str(firmware), 0, verify=True, runner=runner)
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertIn("Verify OK", str(ctx.exception))

    def test_reset_target_commands(self):
        config = {"command": ["openocd"], "scripts": "S", "board": "board.cfg"}
        runner = _Runner(output="")
        res = ocd.reset_target(config, halt=False, runner=runner)
        self.assertTrue(res["success"])
        self.assertEqual(res["state"], "running")
        self.assertIn("reset run", " ".join(runner.calls[0]))
        self.assertIn("shutdown", " ".join(runner.calls[0]))

    def test_resolve_openocd_override_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / "bin" / "openocd.exe"
            scripts = root / "share" / "openocd" / "scripts"
            (scripts / "board").mkdir(parents=True)
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"")
            (scripts / "board" / "esp32s3-builtin.cfg").write_text("# test", encoding="utf-8")
            with mock.patch.dict(os.environ, {
                "OMNI_OPENOCD": str(exe), "OMNI_OPENOCD_SCRIPTS": str(scripts),
            }):
                cfg = ocd.resolve_openocd()
            self.assertEqual(cfg["exe"], str(exe))
            self.assertEqual(cfg["scripts"], str(scripts))
            self.assertEqual(cfg["board"], "board/esp32s3-builtin.cfg")


class JtagBackendTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="omni-target-lease-")
        self.addCleanup(self.temp.cleanup)
        self._env = mock.patch.dict(os.environ, {"OMNI_TARGET_LEASE_DIR": self.temp.name})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.config = {"command": ["openocd"], "scripts": "S", "board": "board.cfg"}
        self.runner = _Runner()
        self.events = []
        self.sessions = []

        def factory(config, uid):
            session = _FakeSession(self.events)
            self.sessions.append(session)
            return session

        self.backend = EspJtagBackend(
            channel_provider=lambda uid: dict(CHANNEL),
            runner=self.runner,
            openocd_provider=lambda: self.config,
            session_factory=factory,
        )
        self.firmware = Path(self.temp.name) / "app.bin"
        self.firmware.write_bytes(b"\xE9" + b"\x00" * 63)

    def test_program_via_jtag_uses_target_lease_and_releases(self):
        result = self.backend.program(CHANNEL["uid"], str(self.firmware), 0)
        self.assertEqual(result["bytes_written"], 64)
        self.assertEqual(result["port"], "COM15")
        self.assertEqual(result["uid"], CHANNEL["uid"])
        self.assertIsNone(target_lease.status(CHANNEL["uid"]))
        self.assertIn("program_esp", " ".join(self.runner.calls[0]))

    def test_target_lease_blocks_esptool_and_jtag(self):
        target_lease.acquire(CHANNEL["uid"], "other:owner", "other", "flash")
        try:
            with self.assertRaises(EspError) as ctx:
                self.backend.program(CHANNEL["uid"], str(self.firmware))
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn("占用", str(ctx.exception))
            self.assertEqual(self.runner.calls, [])
            with self.assertRaises(EspError) as ctx:
                self.backend.debug_status(CHANNEL["uid"])
            self.assertEqual(ctx.exception.status_code, 409)
        finally:
            target_lease.release(CHANNEL["uid"], "other:owner")

    def test_esptool_program_respects_target_lease(self):
        with tempfile.TemporaryDirectory(prefix="omni-esp-ch-") as chdir:
            with mock.patch.dict(os.environ, {"OMNI_TARGET_LEASE_DIR": chdir}):
                target_lease.acquire("esp-usb-jtag:com23", "jtag:owner", "esp", "debug")
                backend = EspSerialJtagBackend(
                    channel_provider=lambda: scan_channels([type("P", (), {
                        "device": "COM23", "hwid": "USB VID:PID=303A:1001 SER=ABC MI_00",
                        "vid": 0x303A, "pid": 0x1001, "serial_number": "ABC",
                        "description": "USB 串行设备",
                    })()]),
                    runner=self.runner, esptool_provider=lambda: ["esptool-mock"],
                )
                firmware = Path(chdir) / "app.bin"
                firmware.write_bytes(b"\xE9")
                try:
                    # Use an isolated COM lease dir as well.
                    with mock.patch.dict(os.environ, {"OMNI_COM_LEASE_DIR": chdir}):
                        with self.assertRaises(EspError) as ctx:
                            backend.program("esp-usb-jtag:com23", str(firmware))
                    self.assertEqual(ctx.exception.status_code, 409)
                    self.assertEqual(self.runner.calls, [])
                finally:
                    target_lease.release("esp-usb-jtag:com23", "jtag:owner")

    def test_debug_session_lifecycle_and_operations(self):
        status = self.backend.debug_status(CHANNEL["uid"])
        self.assertEqual(status["state"], "running")
        self.assertIsNotNone(target_lease.status(CHANNEL["uid"]))
        # Reuse the same session for further operations.
        self.backend.debug_halt(CHANNEL["uid"])
        self.backend.debug_run(CHANNEL["uid"])
        self.backend.debug_reset(CHANNEL["uid"], "halt")
        regs = self.backend.debug_regs(CHANNEL["uid"])
        self.assertEqual(regs["registers"][0]["name"], "pc")
        mem = self.backend.debug_mem_read(CHANNEL["uid"], 0x3FC91AE8, 4, 8)
        self.assertEqual(mem["data_hex"], "00010203")
        written = self.backend.debug_mem_write(CHANNEL["uid"], 0x3FC91AE8, 8, [1, 2])
        self.assertEqual(written["written"], 2)
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.events, ["start"])
        stopped = self.backend.debug_stop(CHANNEL["uid"])
        self.assertTrue(stopped["stopped"])
        self.assertIsNone(target_lease.status(CHANNEL["uid"]))
        self.assertIn("stop", self.events)
        again = self.backend.debug_stop(CHANNEL["uid"])
        self.assertTrue(again["success"])
        self.assertTrue(again["stopped"])

    def _scripted_backend(self, events, sessions, *, settle=0.01, poll=0.001):
        queue = list(sessions)

        def factory(config, uid):
            if not queue:
                raise AssertionError("unexpected extra OpenOCD session")
            return queue.pop(0)

        return EspJtagBackend(
            channel_provider=lambda uid: dict(CHANNEL),
            runner=self.runner,
            openocd_provider=lambda: self.config,
            session_factory=factory,
            settle_seconds=settle,
            poll_seconds=poll,
        )

    def test_debug_run_recovers_stale_di_in_session(self):
        events = []
        session = _ScriptedSession(
            events, _dbg_status("halted", pc=0x40374B53),
            resume_states=[_dbg_status("halted", pc=0x40374B58),
                           _dbg_status("running")],
            reset_results={"halt": _dbg_status("halted")})
        backend = self._scripted_backend(events, [session])
        uid = CHANNEL["uid"]
        backend.debug_bp_add(uid, 0x40374B3F)
        result = backend.debug_run(uid)
        self.assertEqual(result["state"], "running")
        self.assertTrue(result["recovered"])
        self.assertEqual(result["recovery_reason"], "stale-debugcause-di")
        self.assertEqual(result["recovery_action"], "session_reset")
        self.assertIn(("reset", "halt"), events)
        self.assertNotIn("stop", events)
        backend.debug_stop(uid)

    def test_debug_run_falls_back_to_fresh_openocd_reset(self):
        events = []
        first = _ScriptedSession(
            events, _dbg_status("halted", pc=0x40374B53),
            resume_states=[_dbg_status("halted", pc=0x40374B53),
                           _dbg_status("halted", pc=0x40374B53)],
            reset_results={"halt": _dbg_status("halted")})
        second = _ScriptedSession(
            events, _dbg_status("halted", pc=0x40000400),
            resume_states=[_dbg_status("running")])
        backend = self._scripted_backend(events, [first, second])
        uid = CHANNEL["uid"]
        backend.debug_bp_add(uid, 0x40374B3F)
        result = backend.debug_run(uid)
        self.assertEqual(result["state"], "running")
        self.assertTrue(result["recovered"])
        self.assertEqual(result["recovery_action"], "openocd_reset")
        self.assertIn("stop", events)
        self.assertEqual(events.count(("bp_add", 0x40374B3F, 2, True)), 2)
        self.assertTrue(any("reset halt" in " ".join(call) for call in self.runner.calls))
        backend.debug_stop(uid)

    def test_debug_run_does_not_reset_on_normal_breakpoint(self):
        events = []
        session = _ScriptedSession(
            events, _dbg_status("halted", pc=0x40374B24),
            resume_states=[_dbg_status("halted", pc=0x403759E2,
                                       debugcause=0x02, debug_reason="breakpoint")])
        backend = self._scripted_backend(events, [session])
        result = backend.debug_run(CHANNEL["uid"])
        self.assertEqual(result["state"], "halted")
        self.assertFalse(result.get("recovered", False))
        self.assertNotIn(("reset", "halt"), events)
        self.assertNotIn("stop", events)
        backend.debug_stop(CHANNEL["uid"])

    def test_debug_run_does_not_reset_on_normal_resume(self):
        events = []
        session = _ScriptedSession(
            events, _dbg_status("halted", pc=0x40374B24),
            resume_states=[_dbg_status("running")])
        backend = self._scripted_backend(events, [session])
        result = backend.debug_run(CHANNEL["uid"])
        self.assertEqual(result["state"], "running")
        self.assertFalse(result.get("recovered", False))
        self.assertNotIn(("reset", "halt"), events)
        backend.debug_stop(CHANNEL["uid"])

    def test_debug_reset_run_recovers_stale_di(self):
        events = []
        session = _ScriptedSession(
            events, _dbg_status("halted", pc=0x40374B53),
            resume_states=[_dbg_status("halted", pc=0x40374B58),
                           _dbg_status("running")],
            reset_results={"halt": _dbg_status("halted")})
        backend = self._scripted_backend(events, [session])
        result = backend.debug_reset(CHANNEL["uid"], "run")
        self.assertEqual(result["state"], "running")
        self.assertTrue(result["recovered"])
        self.assertEqual(result["recovery_action"], "session_reset")
        self.assertGreaterEqual(events.count(("reset", "halt")), 2)
        backend.debug_stop(CHANNEL["uid"])

    def test_debug_reset_halt_keeps_breakpoints(self):
        events = []
        session = _ScriptedSession(
            events, _dbg_status("halted"),
            reset_results={"halt": _dbg_status("halted")})
        backend = self._scripted_backend(events, [session])
        uid = CHANNEL["uid"]
        backend.debug_bp_add(uid, 0x40374B3F)
        backend.debug_reset(uid, "halt")
        self.assertEqual(events.count(("bp_add", 0x40374B3F, 2, True)), 1)
        self.assertIn(0x40374B3F, session.breakpoints)
        backend.debug_stop(uid)

    def test_debug_status_exposes_debugcause_and_reason(self):
        events = []
        session = _ScriptedSession(events, _dbg_status("halted", pc=0x40374B53))
        backend = self._scripted_backend(events, [session])
        status = backend.debug_status(CHANNEL["uid"])
        self.assertEqual(status["debugcause"], 0x20)
        self.assertEqual(status["debug_reason"], "debug-request")
        backend.debug_stop(CHANNEL["uid"])

    def test_openocd_status_reads_debugcause_and_reason(self):
        session = ocd.OpenOcdSession(self.config, "uid")

        def rpc(command, timeout=None):
            if command.endswith("curstate"):
                return "halted\n"
            if "get_reg -force {pc}" in command:
                return "pc 0x40374b24\n"
            if "get_reg -force {debugcause}" in command:
                return "debugcause 0x00000020\n"
            if command.endswith("debug_reason"):
                return "debug-request\n"
            raise AssertionError(command)

        session._rpc = rpc
        status = session.status()
        self.assertEqual(status["state"], "halted")
        self.assertEqual(status["pc"], 0x40374B24)
        self.assertEqual(status["debugcause"], 0x20)
        self.assertEqual(status["debug_reason"], "debug-request")

    def test_unsupported_jtag_flash_ops_are_501(self):
        for fn in (
            lambda: self.backend.verify(CHANNEL["uid"], str(self.firmware)),
            lambda: self.backend.erase(CHANNEL["uid"], "chip"),
            lambda: self.backend.readback(CHANNEL["uid"], 0, 4),
            lambda: self.backend.program(CHANNEL["uid"], str(self.firmware), erase="chip"),
        ):
            with self.assertRaises(EspError) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 501)

    def test_step_and_breakpoints_with_reapply_across_sessions(self):
        uid = CHANNEL["uid"]
        self.assertEqual(self.backend.debug_step(uid)["state"], "halted")
        with self.assertRaises(EspError) as ctx:
            self.backend.debug_step(uid, "over")
        self.assertEqual(ctx.exception.status_code, 501)
        added = self.backend.debug_bp_add(uid, 0x40374B3F)
        self.assertTrue(added["success"])
        listed = self.backend.debug_bp_list(uid)
        self.assertEqual(listed["breakpoints"][0]["address"], 0x40374B3F)
        # CLI stops the OpenOCD session after each command: the backend must
        # keep the hardware breakpoint list and reapply it on the next session.
        self.backend.debug_stop(uid)
        self.backend.debug_status(uid)
        self.assertEqual(len(self.sessions), 2)
        self.assertIn(("bp_add", 0x40374B3F, 2, True), self.events)
        self.backend.debug_bp_remove(uid, 0x40374B3F)
        self.assertIn(("bp_remove", 0x40374B3F), self.events)
        self.backend.debug_stop(uid)
        self.backend.debug_bp_clear(uid)
        self.backend.debug_stop(uid)
        # A new session must not reapply a breakpoint that was cleared.
        before = self.events.count(("bp_add", 0x40374B3F, 2, True))
        self.backend.debug_status(uid)
        after = self.events.count(("bp_add", 0x40374B3F, 2, True))
        self.assertEqual(before, after)

    def test_breakpoint_config_snapshot_keeps_disabled_and_source(self):
        uid = CHANNEL["uid"]
        address = 0x403759E2
        self.backend._resolve_source_path = mock.MagicMock(return_value="D:/x/main.c")
        self.backend._gdb = mock.MagicMock(
            return_value='Line 53 of "D:/x/main.c" starts at address 0x403759e2 <main+58>.'
        )
        self.backend.debug_bp_add_source(uid, "main.c", 53, 2)
        listed = self.backend.debug_bp_list(uid)
        self.assertEqual(listed["breakpoints"][0]["address"], address)
        configured = listed["configured_breakpoints"]
        self.assertEqual(len(configured), 1)
        self.assertEqual(configured[0]["address"], address)
        self.assertTrue(configured[0]["enabled"])
        self.assertTrue(configured[0]["active"])
        self.assertEqual(configured[0]["source"], {"file": "main.c", "line": 53})

        self.backend.debug_bp_set_enabled(uid, address, False)
        listed = self.backend.debug_bp_list(uid)
        self.assertEqual(listed["breakpoints"], [])
        configured = listed["configured_breakpoints"][0]
        self.assertFalse(configured["enabled"])
        self.assertFalse(configured["active"])
        self.assertEqual(configured["source"], {"file": "main.c", "line": 53})

        self.backend.debug_bp_set_enabled(uid, address, True)
        listed = self.backend.debug_bp_list(uid)
        self.assertEqual(listed["breakpoints"][0]["address"], address)
        configured = listed["configured_breakpoints"][0]
        self.assertTrue(configured["enabled"])
        self.assertTrue(configured["active"])

        self.backend.debug_bp_remove(uid, address)
        self.assertEqual(self.backend.debug_bp_list(uid)["configured_breakpoints"], [])

    def test_channel_descriptor_advertises_transports(self):
        with mock.patch("core.esp_backend._openocd.availability",
                        return_value={"available": True, "path": "o", "scripts": "s",
                                      "reason": ""}):
            channels = EspSerialJtagBackend(channel_provider=lambda: [dict(CHANNEL)]).list_channels()
        ch = channels[0]
        kinds = [t["kind"] for t in ch["transports"]]
        self.assertEqual(kinds, ["cdc", "usb-jtag"])
        self.assertTrue(ch["transports"][1]["available"])
        self.assertIn("debug.halt", ch["capabilities"])
        self.assertIn("flash.program", ch["transports"][1]["capabilities"])
        self.assertNotIn("flash.readback", ch["transports"][1]["capabilities"])
        with mock.patch("core.esp_backend._openocd.availability",
                        return_value={"available": False, "path": None, "scripts": None,
                                      "reason": "missing"}):
            ch2 = EspSerialJtagBackend(channel_provider=lambda: [dict(CHANNEL)]).list_channels()[0]
        self.assertFalse(ch2["transports"][1]["available"])
        self.assertEqual(ch2["transports"][1]["capabilities"], [])
        self.assertNotIn("debug.halt", ch2["capabilities"])


class GdbParserTest(unittest.TestCase):
    def test_parsers(self):
        from core import gdb_runner as gdb
        bt = ("#0  0x40374b3f in timebase_delay_ms (ms=5) at D:/x/timebase.c:176\n"
              "#1  0x403759ea in main () at D:/x/main.c:53\n")
        frames = gdb.parse_backtrace(bt)
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0]["function"], "timebase_delay_ms")
        self.assertEqual(frames[0]["line"], 176)
        self.assertEqual(frames[1]["file"], "D:/x/main.c")
        line = gdb.parse_line_info(
            'Line 53 of "D:/x/main.c" starts at address 0x403759e2 <main+58> and ends at 0x403759ea.')
        self.assertEqual(line, {"file": "D:/x/main.c", "line": 53, "function": "main"})
        self.assertEqual(gdb.parse_info_line(
            'Line 53 of "D:/x/main.c" starts at address 0x403759e2 <main+58>.'), 0x403759E2)
        sources = gdb.parse_info_sources(
            "Source files for which symbols have been read in:\n\n"
            "D:\\a\\main.c, C:\\b\\stdio.h, D:\\c\\time.c\n")
        self.assertEqual(sources, ["D:\\a\\main.c", "C:\\b\\stdio.h", "D:\\c\\time.c"])
        funcs = gdb.parse_functions(
            "All defined functions:\n\nFile D:/x.c:\n0x40374b38  in timebase_delay_ms\n")
        self.assertEqual(funcs[0]["name"], "timebase_delay_ms")
        dis = gdb.parse_disassemble(
            "Dump of assembler code for function main:\n"
            "   0x403759a8 <+0>: 006136 entry a1, 48\n"
            "   0x403759ae <+6>: 201110 or a1, a1, a1\n")
        self.assertEqual(dis[0]["bytes"], "006136")
        self.assertEqual(dis[0]["mnemonic"], "entry")
        self.assertEqual(dis[1]["op_str"], "a1, a1, a1")
        callees = gdb.parse_call_targets(
            "   0x403759b1 <+9>: call8 0x40374bf0 <console_init>\n"
            "   0x403759b1 <+9>: call8 0x40374bf0 <console_init>\n")
        self.assertEqual(len(callees), 1)
        self.assertEqual(callees[0]["name"], "console_init")


class BundledToolsTest(unittest.TestCase):
    def test_bundled_sidecars_precede_idf_and_path(self):
        from core import esp_backend as eb
        from core import gdb_runner as gdb
        with tempfile.TemporaryDirectory(prefix="omni-sidecars-") as tmp:
            root = Path(tmp)
            (root / "esptool").mkdir()
            (root / "esptool" / "esptool.exe").write_bytes(b"")
            (root / "openocd" / "bin").mkdir(parents=True)
            (root / "openocd" / "bin" / "openocd.exe").write_bytes(b"")
            scripts = root / "openocd" / "share" / "openocd" / "scripts"
            (scripts / "board").mkdir(parents=True)
            (scripts / "board" / "esp32s3-builtin.cfg").write_text("#", encoding="utf-8")
            (root / "gdb").mkdir()
            (root / "gdb" / "xtensa-esp32s3-elf-gdb.exe").write_bytes(b"")
            env = {
                "OMNI_BUNDLED_TOOLS_DIR": str(root),
                "OMNI_ESPTOOL": "", "OMNI_OPENOCD": "", "OMNI_OPENOCD_SCRIPTS": "",
                "OMNI_GDB": "", "IDF_TOOLS_PATH": "",
                "OPENOCD_SCRIPTS": "C:/stale/openocd/scripts",
            }
            with mock.patch.dict(os.environ, env):
                self.assertEqual(eb.EspSerialJtagBackend._resolve_esptool(),
                                 [str(root / "esptool" / "esptool.exe")])
                cfg = ocd.resolve_openocd()
                self.assertEqual(cfg["exe"], str(root / "openocd" / "bin" / "openocd.exe"))
                self.assertEqual(cfg["scripts"], str(scripts))
                self.assertEqual(gdb.resolve_gdb(), [str(root / "gdb" / "xtensa-esp32s3-elf-gdb.exe")])
            with mock.patch.dict(os.environ, {**env, "OMNI_GDB": str(root / "custom-gdb.exe")}):
                (root / "custom-gdb.exe").write_bytes(b"")
                self.assertEqual(gdb.resolve_gdb(), [str(root / "custom-gdb.exe")])


if __name__ == "__main__":
    unittest.main()
