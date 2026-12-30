# OMNI Link
# Copyright (c) 2026 LuckkMaker
# SPDX-License-Identifier: MIT
"""RTOS 任务视图后端。

复用 pyOCD 自带的 RTOS 线程插件读取目标上的任务/线程信息。
CLI 与 GUI 只消费规范化后的 JSON，不直接依赖 pyOCD 内部结构。
"""

from __future__ import annotations

import logging

from pyocd.debug.symbols import SymbolProvider
from pyocd.rtos.argon import ArgonThreadProvider
from pyocd.rtos.freertos import FreeRTOSThreadProvider
from pyocd.rtos.rtx5 import RTX5ThreadProvider
from pyocd.rtos.threadx import ThreadXThreadProvider
from pyocd.rtos.zephyr import ZephyrThreadProvider

from core.elf_backend import elf_backend
from core.pyocd_backend import backend, register_session_closed

logger = logging.getLogger("omni-link.rtos")

# 显式注册，避免依赖 pyOCD 的 entry_points 元数据（内置 pyOCD 不一定带 dist-info）。
# 顺序影响自动检测优先级：FreeRTOS 与 CMSIS-FreeRTOS 共用同一插件。
_PLUGINS = (
    ("freertos", "FreeRTOS", FreeRTOSThreadProvider),
    ("rtx5", "RTX5", RTX5ThreadProvider),
    ("threadx", "ThreadX", ThreadXThreadProvider),
    ("zephyr", "Zephyr", ZephyrThreadProvider),
    ("argon", "Argon", ArgonThreadProvider),
)

_RTOS_NAMES = {key: name for key, name, _ in _PLUGINS}
_ALLOWED_RTOS = set(_RTOS_NAMES)

# FreeRTOS 任务栈用 0xA5 填充未使用区域；从 TCB 的 pxStack 向上扫描连续填充，
# 得到历史最小剩余栈（high water mark）。
_STACK_FILL = 0xA5
_STACK_SCAN_MAX = 8192
_STACK_READ_CHUNK = 256
_THREAD_PXSTACK_OFFSET = 48  # FreeRTOS tskTCB：pxTopOfStack(0)、uxPriority(44)、pxStack(48)

# 把各 RTOS 的状态文案归一化成稳定的 state_kind，CLI/GUI 不依赖插件文案。
_STATE_KIND_BY_NAME = {
    "running": "running",
    "ready": "ready",
    "blocked": "blocked",
    "suspended": "suspended",
    "sleep": "blocked",
    "queue": "blocked",
    "semaphore": "blocked",
    "mutex": "blocked",
    "eventflag": "blocked",
    "blockmemory": "blocked",
    "bytememory": "blocked",
    "iodriver": "blocked",
    "file": "blocked",
    "tcpip": "blocked",
    "prioritychange": "blocked",
    "terminated": "terminated",
    "completed": "terminated",
    "inactive": "terminated",
    "deleted": "terminated",
    "handler": "handler",
}


class RtosError(RuntimeError):
    """可预期的 RTOS 读取失败（未连接/未暂停/未加载 ELF 等）。"""


class _ElfSymbolProvider(SymbolProvider):
    """把 elf_backend 的符号解码器适配成 pyOCD 的 SymbolProvider。"""

    def __init__(self, symbol_decoder):
        self._symbol_decoder = symbol_decoder

    def get_symbol_value(self, name):
        symbol = self._symbol_decoder.get_symbol_for_name(name)
        return symbol.address if symbol is not None else None


class RtosBackend:
    def __init__(self):
        # uid -> {"key": str, "name": str, "provider": ThreadProvider, "cache_key": tuple}
        self._providers: dict[str, dict] = {}

    def invalidate(self, uid: str) -> None:
        """清理某个探针的 RTOS 插件缓存。"""
        self._providers.pop(uid, None)

    def list_tasks(self, uid: str, rtos_name: str | None = None,
                   include_stack: bool = False) -> dict:
        """读取并规范化目标任务/线程列表。

        ``rtos_name`` 为 None 时自动检测；否则只尝试指定插件。
        ``include_stack`` 为 True 时扫描 FreeRTOS 任务栈剩余字节。
        目标必须已暂停，否则抛 ``RtosError``。
        """
        if rtos_name is not None and rtos_name not in _ALLOWED_RTOS:
            raise RtosError(f"不支持的 RTOS：{rtos_name}")

        if not backend.is_connected(uid):
            raise RtosError("探针未连接")

        session = backend._get_session(uid)
        if session is None:
            raise RtosError("探针未连接")

        entry = elf_backend._get(uid)
        if entry is None:
            raise RtosError("未加载 ELF，请先执行 omni debug elf load <axf>")

        lock = backend.get_op_lock(uid)
        if not lock.acquire(timeout=5):
            raise RtosError("调试操作进行中，请稍后重试")

        try:
            target = session.target
            if target is None:
                raise RtosError("目标未就绪")
            if not target.is_halted():
                raise RtosError("目标未暂停，请先执行 omni debug halt")

            # pyOCD 的 RTOS 插件按“内核”工作：RTX5 会调用 CortexM 特有的
            # in_thread_mode_on_main_stack()，传 SoCTarget 会 AttributeError。
            core = self._select_core(target)

            cache_key = (
                id(session),
                entry.get("path"),
                entry.get("mtime"),
                id(entry.get("symbol_decoder")),
                rtos_name,
            )
            cached = self._providers.get(uid)
            if cached is not None and cached["cache_key"] == cache_key:
                key = cached["key"]
                display_name = cached["name"]
                provider = cached["provider"]
            else:
                self._attach_elf(target, entry.get("path"))
                selected = self._select_provider(
                    core,
                    _ElfSymbolProvider(entry["symbol_decoder"]),
                    rtos_name,
                )
                if selected is None:
                    self.invalidate(uid)
                    return self._not_detected(rtos_name)
                key, display_name, provider = selected
                self._providers[uid] = {
                    "key": key,
                    "name": display_name,
                    "provider": provider,
                    "cache_key": cache_key,
                }

            provider.read_from_target = True
            try:
                # RTX5 的 get_threads() 没有像 FreeRTOS 那样先 update_threads()，
                # 只返回尚未填充的缓存；这里统一在读取前刷新一次。
                if getattr(provider, "is_enabled", False):
                    provider.update_threads()
                threads = provider.get_threads()
            except Exception as exc:
                raise RtosError(f"RTOS 任务读取失败：{exc}") from exc
            tasks = []
            for thread in threads:
                task = self._normalize_thread(thread)
                task["stack"] = None
                if include_stack and key == "freertos":
                    task["stack"] = self._scan_stack(
                        core, task.get("id"), task.get("sp")
                    )
                tasks.append(task)
            scheduler_running = self._scheduler_running(provider)

            result = {
                "success": True,
                "detected": True,
                "rtos": {"id": key, "name": display_name},
                "halted": True,
                "scheduler_running": scheduler_running,
                "stack_supported": key == "freertos",
                "count": len(tasks),
                "tasks": tasks,
            }
            if not tasks and scheduler_running is False:
                result["reason"] = "已检测到 RTOS，但调度器尚未运行"
            return result
        finally:
            lock.release()

    def _select_provider(self, target, symbol_provider, rtos_name):
        for key, display_name, provider_class in _PLUGINS:
            if rtos_name is not None and key != rtos_name:
                continue
            try:
                provider = provider_class(target)
                if provider.init(symbol_provider):
                    return key, display_name, provider
            except Exception as exc:  # pragma: no cover - 依赖具体目标内存
                logger.debug("RTOS 插件 %s 初始化失败：%s", key, exc)
        return None

    @staticmethod
    def _select_core(target):
        """取插件要用的内核：优先 selected_core，其次第一颗核。"""
        core = getattr(target, "selected_core", None)
        if core is not None:
            return core
        cores = getattr(target, "cores", None)
        if cores:
            return cores[min(cores)]
        return target

    @staticmethod
    def _attach_elf(target, elf_path):
        """把 ELF 挂到目标上。

        FreeRTOS 插件在没有 ELF 时会用相邻符号地址推算 pxReadyTasksLists
        大小；链接器重排后可能得到错误的优先级数量。挂上 ELF 后插件改用
        符号表里的真实大小，同时 SoCTarget 会把 ELF 分发给各内核。
        """
        if not elf_path:
            return
        try:
            target.elf = elf_path
        except Exception as exc:  # pragma: no cover - 依赖 ELF/目标
            logger.debug("设置 target.elf 失败：%s", exc)

    @staticmethod
    def _scheduler_running(provider):
        getter = getattr(provider, "get_is_running", None)
        if getter is not None:
            try:
                return bool(getter())
            except Exception:
                return None
        # 部分插件（RTX5 / ThreadX）没有 get_is_running，用 is_enabled 近似。
        try:
            enabled = getattr(provider, "is_enabled", None)
            return enabled if isinstance(enabled, bool) else None
        except Exception:
            return None

    @staticmethod
    def _normalize_thread(thread) -> dict:
        description = ""
        try:
            description = thread.description or ""
        except Exception:
            pass

        state = getattr(thread, "state", None)
        state_name = None
        if description:
            state_name = description.split(";", 1)[0].strip()
        if not state_name and state is not None:
            state_name = str(state)

        priority = getattr(thread, "priority", None)
        current = False
        try:
            current = bool(thread.is_current)
        except Exception:
            pass

        sp = None
        getter = getattr(thread, "get_stack_pointer", None)
        if getter is not None:
            try:
                sp = getter()
            except Exception:
                sp = None

        kind = "handler" if "HandlerMode" in type(thread).__name__ else "thread"
        return {
            "id": getattr(thread, "unique_id", None),
            "name": getattr(thread, "name", None) or "<unnamed>",
            "state": state_name,
            "state_kind": RtosBackend._state_kind(
                type(thread).__name__, state_name, current
            ),
            "state_id": state if isinstance(state, int) else None,
            "priority": priority,
            "current": current,
            "sp": sp,
            "description": description,
            "kind": kind,
        }

    @staticmethod
    def _state_kind(type_name: str, state_name: str | None, current: bool) -> str:
        """把插件状态归一化成稳定枚举，避免 CLI 依赖英文描述。"""
        if "HandlerMode" in type_name:
            return "handler"
        if current:
            return "running"
        name = (state_name or "").strip().casefold()
        if name.startswith("waiting"):
            return "blocked"
        return _STATE_KIND_BY_NAME.get(name, "unknown")

    @staticmethod
    def _scan_stack(core, tcb, sp):
        """扫描 FreeRTOS 任务栈的 0xA5 填充，返回高水位剩余字节。

        FreeRTOS 在创建任务时用 0xA5 填满整个栈；运行后栈底会保留一段未触碰
        的填充。从 TCB 的 ``pxStack`` 向上扫描到第一个非填充字节，即历史最小
        剩余栈（与 ``uxTaskGetStackHighWaterMark`` 语义一致）。
        """
        if not isinstance(tcb, int) or tcb <= 0:
            return None
        try:
            px_stack = core.read32(tcb + _THREAD_PXSTACK_OFFSET)
        except Exception:
            return None
        if not isinstance(px_stack, int) or px_stack <= 0:
            return None
        # Cortex-M 栈向下增长，栈底必须低于当前 SP；明显异常时不猜。
        if isinstance(sp, int) and sp > 0 and px_stack >= sp:
            return None

        start = px_stack
        end = start + _STACK_SCAN_MAX
        memory_map = getattr(core, "memory_map", None)
        if memory_map is not None:
            try:
                region = memory_map.get_region_for_address(px_stack)
            except Exception:
                region = None
            if region is not None:
                end = min(end, getattr(region, "end", end))
        if end <= start:
            return None

        free = 0
        addr = start
        while addr < end:
            length = min(_STACK_READ_CHUNK, end - addr)
            try:
                data = core.read_memory_block8(addr, length)
            except Exception:
                return {"free_bytes": free, "truncated": False,
                        "source": "fill-0xA5"}
            if not data or len(data) != length:
                return {"free_bytes": free, "truncated": False,
                        "source": "fill-0xA5"}
            for value in data:
                if value != _STACK_FILL:
                    return {"free_bytes": free, "truncated": False,
                            "source": "fill-0xA5"}
                free += 1
            addr += length

        return {
            "free_bytes": free,
            "truncated": free >= _STACK_SCAN_MAX,
            "source": "fill-0xA5",
        }

    @staticmethod
    def _not_detected(rtos_name: str | None) -> dict:
        if rtos_name is None:
            reason = (
                "未在 ELF 符号中找到受支持 RTOS 的内核符号；"
                "确认调度器已启动且 ELF 与固件一致"
            )
        else:
            reason = f"指定的 RTOS 插件未匹配：{rtos_name}"
        return {
            "success": True,
            "detected": False,
            "rtos": None,
            "halted": True,
            "scheduler_running": None,
            "stack_supported": False,
            "count": 0,
            "tasks": [],
            "reason": reason,
        }


rtos_backend = RtosBackend()
register_session_closed(rtos_backend.invalidate)
