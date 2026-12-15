"""按探针的生命周期上下文（连接 → 断开）。

每个探针从"开始连接"起创建一份 :class:`ProbeContext`，连接期间跨模块共享的
状态（设备状态、固件代际号、访问锁、连接参数）都挂在它上面；断开时由
:meth:`ProbeRegistry.teardown` 统一跑各子系统清理并移除条目，避免每个模块
各自按 uid 维护字典、各自监听断开导致的状态漂移和清理遗漏。

设计约束：
- **唯一写入者**：状态字段只由 pyocd_backend（connect/disconnect）和
  reset 路径修改；其它模块只读快照。
- **不在持锁时做硬件 I/O**：清理钩子在锁外执行。
- 子系统（RTT/Monitor/Commander）的清理在这里惰性导入并统一收口，
  避免模块间互相 import 造成循环依赖。
"""

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from core.events import event_manager


@dataclass
class ProbeContext:
    """单个探针在"已连接"期间的共享状态容器。"""

    uid: str
    # connecting / connected / error / disconnected
    state: str = "disconnected"
    # 固件代际号：每次成功连接、每次复位（device.reset）都会 +1。
    # 订阅者（RTT 会话、Monitor 采样等）据此判断自己的状态是否已过期。
    generation: int = 0
    # 该探针的调试/刷新协调锁（原先在 pyocd_backend 里按 uid 惰性维护，
    # 现在归 context 所有，保证只有一个锁实例）。
    op_lock: threading.Lock = field(default_factory=threading.Lock)
    target: Optional[dict] = None
    connect_params: dict = field(default_factory=dict)
    error: Optional[str] = None
    connected_at: float = 0.0
    # 附加状态（最近一次复位原因/时间等）
    meta: dict = field(default_factory=dict)
    cleanups: list[Callable[[], None]] = field(default_factory=list)
    # 目标被哪些子系统“有意暂停”了（zone / rtt / monitor）。
    # RTT 轮询线程只把“没有 halt owner”的暂停当成硬件复位后的 reset-catch 并自动
    # resume；集合非空说明暂停是用户操作的结果，不能被自动恢复。
    halt_owners: set[str] = field(default_factory=set)

    def snapshot(self) -> dict:
        return {
            "uid": self.uid,
            "state": self.state,
            "generation": self.generation,
            "target": self.target,
            "connect_params": dict(self.connect_params),
            "error": self.error,
            "connected_at": self.connected_at,
            "meta": dict(self.meta),
        }


class ProbeRegistry:
    """uid -> ProbeContext 注册表。"""

    def __init__(self):
        self._contexts: dict[str, ProbeContext] = {}
        self._lock = threading.RLock()

    # ── 生命周期 ────────────────────────────────────────────

    def get(self, uid: str) -> Optional[ProbeContext]:
        with self._lock:
            return self._contexts.get(uid)

    def get_or_create(self, uid: str) -> ProbeContext:
        with self._lock:
            ctx = self._contexts.get(uid)
            if ctx is None:
                ctx = ProbeContext(uid=uid)
                self._contexts[uid] = ctx
            return ctx

    def begin_connect(self, uid: str, params: Optional[dict] = None) -> ProbeContext:
        """开始一次连接尝试：保留条目（UI 可显示 connecting/error），复位错误态。"""
        with self._lock:
            ctx = self._contexts.get(uid)
            if ctx is None:
                ctx = ProbeContext(uid=uid)
                self._contexts[uid] = ctx
            ctx.state = "connecting"
            ctx.error = None
            ctx.connect_params = dict(params or {})
            return ctx

    def mark_connected(self, uid: str, target: Optional[dict] = None) -> ProbeContext:
        """连接成功：代际号 +1，表示"新的一段固件运行周期"。"""
        with self._lock:
            ctx = self.get_or_create(uid)
            ctx.state = "connected"
            ctx.target = target
            ctx.error = None
            ctx.connected_at = time.time()
            ctx.generation += 1
            ctx.meta.pop("last_reset", None)
            # 新的一段固件运行周期：上一轮的任何“有意暂停”都已失效
            ctx.halt_owners.clear()
            return ctx

    def mark_error(self, uid: str, error: Optional[str]) -> ProbeContext:
        with self._lock:
            ctx = self.get_or_create(uid)
            ctx.state = "error"
            ctx.error = error
            return ctx

    # ── 暂停归属 ────────────────────────────────────────────

    def acquire_halt(self, uid: str, owner: str) -> None:
        """登记“owner 子系统有意让目标保持暂停”。

        取代原先 rtt_backend 里的 ``set_user_halted`` 布尔旁路：Zone/Monitor/RTT
        的用户暂停统一记在这里，RTT 轮询线程据此跳过自动 resume，不再需要各模块
        反向读写 RTT 会话的内部字段。
        """
        with self._lock:
            ctx = self._contexts.get(uid)
            if ctx is not None:
                ctx.halt_owners.add(owner)

    def clear_halt(self, uid: str) -> None:
        """目标已被显式恢复运行：清除全部暂停归属。

        恢复动作（Zone/CLI continue、RTT/Monitor run、RTT 启动结束时的 resume）
        直接改变了硬件状态，此前任何 owner 的暂停主张都已不成立，必须一起清掉，
        否则残留的 owner 会让轮询线程从此不敢自动恢复暂停目标。
        """
        with self._lock:
            ctx = self._contexts.get(uid)
            if ctx is not None:
                ctx.halt_owners.clear()

    def halted_by(self, uid: str) -> set[str]:
        """返回当前声明暂停的 owner 集合（无上下文返回空集合）。"""
        with self._lock:
            ctx = self._contexts.get(uid)
            return set(ctx.halt_owners) if ctx is not None else set()

    def add_cleanup(self, uid: str, fn: Callable[[], None]) -> None:
        """登记子系统清理钩子（teardown 时执行，异常不影响其它钩子）。"""
        with self._lock:
            self.get_or_create(uid).cleanups.append(fn)

    def teardown(self, uid: str, reason: str = "disconnect") -> None:
        """断开：标记状态 → 统一清理各子系统 → 移除条目。

        清理在锁外执行（可能包含停止轮询线程、关闭采样等耗时操作）。
        """
        with self._lock:
            ctx = self._contexts.pop(uid, None)
        if ctx is None:
            return
        ctx.state = "disconnected"
        ctx.meta["disconnect_reason"] = reason

        # 子系统清理（惰性导入，避免循环依赖）。任何一项失败不影响其它项。
        for fn in (self._cleanup_rtt, self._cleanup_monitor, self._cleanup_commander,
                   self._cleanup_elf):
            try:
                fn(uid)
            except Exception:
                pass
        for fn in list(ctx.cleanups):
            try:
                fn()
            except Exception:
                pass

    def forget(self, uid: str) -> None:
        """仅移除条目（探针物理拔出等场景）。"""
        with self._lock:
            self._contexts.pop(uid, None)

    def cleanup_all(self) -> None:
        with self._lock:
            uids = list(self._contexts)
        for uid in uids:
            self.teardown(uid, reason="shutdown")

    # ── 复位事件 ────────────────────────────────────────────

    def reset(self, uid: str, reason: str = "debug") -> int:
        """广播一次设备复位：代际号 +1 并 emit ``device.reset``。

        返回递增后的代际号。RTT/Monitor 等订阅者收到事件后应立即作废旧会话，
        不再依赖轮询 DHCSR 去"发现"复位。
        """
        with self._lock:
            ctx = self._contexts.get(uid)
            generation = 0
            if ctx is not None:
                ctx.generation += 1
                generation = ctx.generation
                ctx.meta["last_reset"] = {"reason": reason, "at": time.time()}
        event_manager.emit("device.reset", {
            "uid": uid,
            "generation": generation,
            "reason": reason,
        })
        return generation

    # ── 快照 ────────────────────────────────────────────────

    def snapshot(self, uid: str) -> Optional[dict]:
        """探针状态快照（供 /probes/{uid}/state 与前端对账）。"""
        with self._lock:
            ctx = self._contexts.get(uid)
            if ctx is None:
                return None
            data = ctx.snapshot()
            data["halt_owners"] = sorted(ctx.halt_owners)
        data["rtt"] = self._rtt_status(uid)
        data["monitor"] = self._monitor_status(uid)
        data["activity"] = self._activity(uid)
        return data

    def all_snapshots(self) -> list[dict]:
        with self._lock:
            uids = list(self._contexts)
        return [s for s in (self.snapshot(uid) for uid in uids) if s]

    # ── 子系统适配（惰性导入，避免循环依赖）──────────────────

    @staticmethod
    def _cleanup_rtt(uid: str) -> None:
        from core.rtt_backend import rtt_backend
        rtt_backend.cleanup_probe(uid)

    @staticmethod
    def _cleanup_monitor(uid: str) -> None:
        from core.monitor_backend import monitor_backend
        monitor_backend.on_probe_disconnected(uid)

    @staticmethod
    def _cleanup_commander(uid: str) -> None:
        from core.commander_backend import commander_backend
        commander_backend.reset_context(uid)

    @staticmethod
    def _cleanup_elf(uid: str) -> None:
        """释放该探针的 ELF 解码器（符号表 / DWARF / 源码索引 / 文件句柄）。

        Zone 的 ELF 是随调试会话加载的，探针断开后前端也会清掉 elfPath；后端不释放
        的话这些数据会常驻内存直到应用退出，而且重连后 elf/info 仍返回"已加载"，
        与前端状态不一致（前端以为需要重新加载，后端却还留着旧文件的符号）。
        """
        from core.elf_backend import elf_backend
        elf_backend.close(uid)

    @staticmethod
    def _rtt_status(uid: str) -> Optional[dict]:
        try:
            from core.rtt_backend import rtt_backend
            return {
                "running": rtt_backend.is_running(uid),
                "cb_address": rtt_backend.get_cb_address(uid),
            }
        except Exception:
            return None

    @staticmethod
    def _monitor_status(uid: str) -> Optional[dict]:
        try:
            from core.monitor_backend import monitor_backend
            return {"running": bool(monitor_backend.is_running(uid))}
        except Exception:
            return None

    def _activity(self, uid: str) -> Optional[str]:
        """探针当前是否正在执行操作（调试/Flash/RTT/Monitor）。"""
        ctx = self.get(uid)
        if ctx is None:
            return None
        if not ctx.op_lock.acquire(blocking=False):
            return "调试/Flash 操作进行中"
        ctx.op_lock.release()
        rtt = self._rtt_status(uid) or {}
        if rtt.get("running"):
            return "RTT 会话运行中"
        monitor = self._monitor_status(uid) or {}
        if monitor.get("running"):
            return "Monitor 采样中"
        return None


# 全局单例
probe_registry = ProbeRegistry()
