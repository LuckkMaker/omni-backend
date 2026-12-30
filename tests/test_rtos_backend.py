#!/usr/bin/env python3
# OMNI Backend
# Copyright (c) 2026 LuckkMaker
# SPDX-License-Identifier: MIT
"""RTOS 后端规范化逻辑的离线单元测试（不需要硬件）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
LINK_ROOT = REPO_ROOT / "link"
if str(LINK_ROOT) not in sys.path:
    sys.path.insert(0, str(LINK_ROOT))

from core.rtos_backend import RtosBackend, RtosError  # noqa: E402


class _FakeThread:
    def __init__(self, **kw):
        self.unique_id = kw.get("unique_id", 0x20000000)
        self.name = kw.get("name", "LED")
        self.description = kw.get("description", "Ready; Priority 2")
        self.state = kw.get("state", 2)
        self.priority = kw.get("priority", 2)
        self.is_current = kw.get("is_current", True)
        self._sp = kw.get("sp", 0x20001000)

    def get_stack_pointer(self):
        if self._sp is None:
            raise RuntimeError("boom")
        return self._sp


class RtosNormalizeTest(unittest.TestCase):
    def test_normal_thread(self):
        task = RtosBackend._normalize_thread(_FakeThread())
        self.assertEqual(task["id"], 0x20000000)
        self.assertEqual(task["name"], "LED")
        self.assertEqual(task["state"], "Ready")
        self.assertEqual(task["state_kind"], "running")
        self.assertEqual(task["state_id"], 2)
        self.assertEqual(task["priority"], 2)
        self.assertTrue(task["current"])
        self.assertEqual(task["sp"], 0x20001000)
        self.assertEqual(task["kind"], "thread")

    def test_description_state_wins(self):
        task = RtosBackend._normalize_thread(
            _FakeThread(description="Blocked; Priority 3", state=3, priority=3,
                        is_current=False)
        )
        self.assertEqual(task["state"], "Blocked")
        self.assertEqual(task["state_kind"], "blocked")
        self.assertEqual(task["state_id"], 3)

    def test_waiting_state_is_blocked(self):
        task = RtosBackend._normalize_thread(_FakeThread(
            description="Waiting[Delay]; Priority 24", state=0x13,
            priority=24, is_current=False))
        self.assertEqual(task["state_kind"], "blocked")

    def test_stack_pointer_failure(self):
        task = RtosBackend._normalize_thread(_FakeThread(sp=None))
        self.assertIsNone(task["sp"])

    def test_handler_mode_kind(self):
        class HandlerModeThread(_FakeThread):
            pass

        task = RtosBackend._normalize_thread(HandlerModeThread(description="Handler", state=None))
        self.assertEqual(task["kind"], "handler")
        self.assertEqual(task["state_kind"], "handler")
        self.assertEqual(task["state"], "Handler")
        self.assertIsNone(task["state_id"])

    def test_unnamed(self):
        task = RtosBackend._normalize_thread(_FakeThread(name=""))
        self.assertEqual(task["name"], "<unnamed>")

    def test_not_detected_reason(self):
        auto = RtosBackend._not_detected(None)
        self.assertFalse(auto["detected"])
        self.assertFalse(auto["stack_supported"])
        self.assertIn("ELF", auto["reason"])
        forced = RtosBackend._not_detected("threadx")
        self.assertIn("threadx", forced["reason"])

    def test_scheduler_running_falls_back_to_is_enabled(self):
        class Enabled:
            is_enabled = True

        class Disabled:
            is_enabled = False

        self.assertTrue(RtosBackend._scheduler_running(Enabled()))
        self.assertFalse(RtosBackend._scheduler_running(Disabled()))
        self.assertIsNone(RtosBackend._scheduler_running(object()))


class _StackCore:
    BASE = 0x20000000

    class _MemoryMap:
        @staticmethod
        def get_region_for_address(addr):
            return type("Region", (), {"start": 0x20000000, "end": 0x20002000})()

    memory_map = _MemoryMap()

    def __init__(self, data):
        self.data = data

    def read32(self, addr):
        offset = addr - self.BASE
        return int.from_bytes(self.data[offset:offset + 4], "little")

    def read_memory_block8(self, addr, length):
        offset = addr - self.BASE
        return self.data[offset:offset + length]


class RtosStackScanTest(unittest.TestCase):
    BASE = _StackCore.BASE
    TCB = _StackCore.BASE + 0x300
    PXSTACK = _StackCore.BASE + 0x100

    def _core(self):
        data = bytearray([0xA5] * 0x400)
        start = self.TCB - self.BASE + 48
        data[start:start + 4] = self.PXSTACK.to_bytes(4, "little")
        core = _StackCore(data)
        return core, data

    def test_counts_fill_above_pxstack(self):
        core, data = self._core()
        data[0x180] = 0x01
        stack = RtosBackend._scan_stack(core, self.TCB, self.BASE + 0x200)
        self.assertEqual(stack["free_bytes"], 0x80)
        self.assertFalse(stack["truncated"])
        self.assertEqual(stack["source"], "fill-0xA5")

    def test_invalid_tcb(self):
        core, _ = self._core()
        self.assertIsNone(RtosBackend._scan_stack(core, 0, self.BASE + 0x200))

    def test_non_fill_at_pxstack(self):
        core, data = self._core()
        data[0x100] = 0x00
        stack = RtosBackend._scan_stack(core, self.TCB, self.BASE + 0x200)
        self.assertEqual(stack["free_bytes"], 0)

    def test_pxstack_not_below_sp(self):
        core, _ = self._core()
        self.assertIsNone(RtosBackend._scan_stack(core, self.TCB, self.PXSTACK))


class RtosProviderSelectTest(unittest.TestCase):
    def test_select_first_matching(self):
        calls = []

        class Failing:
            def __init__(self, target):
                calls.append("fail")

            def init(self, provider):
                return False

        class Matching:
            def __init__(self, target):
                calls.append("ok")

            def init(self, provider):
                return True

        with patch(
            "core.rtos_backend._PLUGINS",
            (("freertos", "FreeRTOS", Failing), ("rtx5", "RTX5", Matching)),
        ):
            selected = RtosBackend()._select_provider(object(), object(), None)

        self.assertIsNotNone(selected)
        self.assertEqual(selected[0], "rtx5")
        self.assertEqual(calls, ["fail", "ok"])

    def test_attach_elf(self):
        class Target:
            def __init__(self):
                self.elf = None

        target = Target()
        # FreeRTOS 插件靠 target.elf 读符号真实大小，必须把 ELF 路径传给目标。
        RtosBackend._attach_elf(target, "fw.axf")
        self.assertEqual(target.elf, "fw.axf")

    def test_select_core_prefers_selected(self):
        class Target:
            selected_core = "core0"
            cores = {0: "core0", 1: "core1"}

        self.assertEqual(RtosBackend._select_core(Target()), "core0")

    def test_select_core_falls_back_to_first(self):
        class Target:
            selected_core = None
            cores = {1: "core1", 0: "core0"}

        self.assertEqual(RtosBackend._select_core(Target()), "core0")

    def test_select_forced_skips_others(self):
        calls = []

        class Matching:
            def __init__(self, target):
                calls.append("ok")

            def init(self, provider):
                return True

        with patch(
            "core.rtos_backend._PLUGINS",
            (("freertos", "FreeRTOS", Matching), ("rtx5", "RTX5", Matching)),
        ):
            selected = RtosBackend()._select_provider(object(), object(), "rtx5")

        self.assertEqual(selected[0], "rtx5")
        self.assertEqual(calls, ["ok"])


class RtosListFlowTest(unittest.TestCase):
    class _Lock:
        def acquire(self, timeout=None):
            return True

        def release(self):
            pass

    class _Target:
        class _MemoryMap:
            @staticmethod
            def get_region_for_address(addr):
                return type("Region", (), {"start": 0x20000000, "end": 0x20020000})()

        memory_map = _MemoryMap()

        def __init__(self, halted=True):
            self._halted = halted

        def is_halted(self):
            return self._halted

        def read32(self, addr):
            return 0x20000010

        def read_memory_block8(self, addr, length):
            return bytes(length)

    class _Session:
        def __init__(self, halted=True):
            self.target = RtosListFlowTest._Target(halted)

    class _Provider:
        is_enabled = True

        def __init__(self, target):
            self.read_from_target = False

        def init(self, symbol_provider):
            return True

        def update_threads(self):
            pass

        def get_threads(self):
            return [_FakeThread()]

        def get_is_running(self):
            return True

    class _LazyProvider(_Provider):
        """模拟 RTX5：get_threads() 不刷新，只有 update_threads() 才填充。"""

        def __init__(self, target):
            super().__init__(target)
            self._threads = []

        def update_threads(self):
            self._threads = [_FakeThread()]

        def get_threads(self):
            return list(self._threads)

    def _run(self, halted=True, provider_class=None, include_stack=False):
        fake_session = self._Session(halted)
        with patch("core.rtos_backend._PLUGINS",
                   (("freertos", "FreeRTOS", provider_class or self._Provider),)), \
             patch("core.rtos_backend.backend.is_connected", return_value=True), \
             patch("core.rtos_backend.backend._get_session", return_value=fake_session), \
             patch("core.rtos_backend.backend.get_op_lock", return_value=self._Lock()), \
             patch("core.rtos_backend.elf_backend._get",
                   return_value={"path": "x.axf", "mtime": 1.0, "symbol_decoder": object()}):
            return RtosBackend().list_tasks("u1", None, include_stack)

    def test_list_flow(self):
        result = self._run()
        self.assertTrue(result["detected"])
        self.assertEqual(result["rtos"]["id"], "freertos")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["tasks"][0]["name"], "LED")
        self.assertTrue(result["scheduler_running"])
        self.assertTrue(result["stack_supported"])
        self.assertIsNone(result["tasks"][0]["stack"])

    def test_list_flow_with_stack(self):
        result = self._run(include_stack=True)
        self.assertEqual(result["tasks"][0]["stack"]["free_bytes"], 0)

    def test_lazy_provider_is_refreshed(self):
        result = self._run(provider_class=self._LazyProvider)
        self.assertEqual(result["count"], 1)

    def test_running_target_rejected(self):
        with self.assertRaises(RtosError) as ctx:
            self._run(halted=False)
        self.assertIn("未暂停", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
