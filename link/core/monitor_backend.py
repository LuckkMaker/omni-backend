"""Monitor 后端：下位机变量实时监控与采样

对标 STM32CubeMonitor Direct 模式 + J-Scope，通过 SWD 非侵入读取目标 RAM 变量，
后台采样线程按固定频率批量读取，通过 WebSocket 推送到前端波形显示。

核心约束：
- 采样线程直接调用 session.target.read_memory_block8/block32，绝不调用 target.halt()，
  避免暂停 CPU（现有 PyOCDBackend.read_memory 会 halt，不能复用）。
- 多变量按地址排序后合并邻近地址为批量读，减少 SWD 事务开销。
- 与 RTT 互斥运行（同一探针下两者只能运行其一），避免 SWD 并发冲突。
- Flash/Commander 操作时自动暂停采样，操作完成后恢复。
"""

import os
import time
import struct
import array
import base64
import threading
import logging
from typing import Optional
from collections import deque
from dataclasses import dataclass, field

from core.pyocd_backend import backend
from core.events import event_manager
from core.probe_registry import probe_registry
from core.session_recorder import SessionRecorder
from core.monitor_rtt_plus import (
    CONFIG_CHANNEL_NAME,
    DATA_CHANNEL_NAME,
    TYPE_CONFIG_ACK,
    TYPE_SAMPLE,
    FrameStream,
    SampleTimeline,
    decode_sample,
    encode_config,
)
from core.monitor_jscope import (
    JSCOPE_RTT_PLUS_CONFIG_CHANNEL,
    JSCOPE_RTT_PLUS_DATA_CHANNEL,
    JSCOPE_RTT_PLUS_REPLY_SIZE,
    JScopeRttPlusStream,
    JScopeRttStream,
    encode_rtt_plus_config,
    parse_jscope_rtt_channel,
    parse_rtt_plus_reply,
)

# 采样落盘目录（用户主目录下，跨重启持久化；历史无上限，全览/CSV 从磁盘读）
SESSION_DIR = os.path.join(os.path.expanduser("~"), ".omni-link", "monitor-sessions")

# pyOCD AP/DP 寄存器级常量（用于跨 Block 流水线批量读）
# 借鉴 plink: 直接操作 AP/DP 层，将多个 Block 的 DAP 命令一次 flush 发出，
# 减少 USB 往返次数（deferred_transfers=True 时命令先缓冲、flush 才发送）。
try:
    from pyocd.coresight.ap import (
        MEM_AP_CSW,
        MEM_AP_TAR,
        MEM_AP_DRW,
        CSW_SIZE32,
        DEFAULT_CSW_VALUE,
    )
except Exception:  # pragma: no cover - 编译环境可能无 pyocd，运行时有
    MEM_AP_CSW = 0x00
    MEM_AP_TAR = 0x04
    MEM_AP_DRW = 0x0C
    CSW_SIZE32 = 0x00000002
    DEFAULT_CSW_VALUE = 0x00000010

logger = logging.getLogger(__name__)

# 数据类型 -> (struct 格式, 字节大小)
TYPE_MAP = {
    "int8":   ("<b", 1),
    "uint8":  ("<B", 1),
    "int16":  ("<h", 2),
    "uint16": ("<H", 2),
    "int32":  ("<i", 4),
    "uint32": ("<I", 4),
    "float":  ("<f", 4),
}

# 批量读合并阈值：相邻变量地址间隔 <= 此值时合并为一次 USB 事务（字节）
# 64KB：合并条件退化为纯 Block 大小约束（"带宽换时间"，USB 延迟与往返次数
# 成正比、与数据量几乎无关），变量分散时也能聚成少量 Block。
MERGE_GAP = 64 * 1024
# Block 覆盖字节上限（按探针传输类型区分，避免单个 Block 过大）
# - Bulk (CMSIS-DAP v2 / WinUSB)：单包可携带更多命令，2048B = 512 words
# - HID (CMSIS-DAP v1)：包小，1024B 更稳妥
# - unknown：保守 512B
BLOCK_MAX_BYTES_BULK = 2048
BLOCK_MAX_BYTES_HID = 1024
BLOCK_MAX_BYTES_DEFAULT = 512
# Block 最小有效载荷比例：合并后有效变量字节 / 覆盖总字节 低于此值则不合并，
# 避免为少量变量读取大段无关 RAM（防止带宽浪费）
MIN_PAYLOAD_RATIO = 0.20
# 高频推送批量阈值：当待推送样本数达到此值时打包一次 WS 推送
PUSH_BATCH = 8
# 错误退避上限
MAX_BACKOFF = 0.5


@dataclass
class MonitoredVariable:
    """被监视的变量"""
    id: str
    name: str
    address: int
    type: str               # int8/uint8/int16/uint16/int32/uint32/float
    size: int               # 字节数
    remark: str = ""        # 用户备注
    refresh_sec: float = 0  # 独立刷新周期（0=跟随全局采样率）


@dataclass
class SamplePoint:
    """单个采样点"""
    t_ms: float             # 相对采样起点的毫秒时间戳
    values: dict            # {var_id: value}


class RingBuffer:
    """环形缓冲区，存储最近 N 个采样点

    高频采样时自动覆盖最旧数据。支持暂停后回看、CSV 导出。
    """

    def __init__(self, max_points: int = 300000):
        self._buf: deque = deque(maxlen=max_points)
        self._lock = threading.Lock()

    def push(self, t_ms: float, values: dict):
        with self._lock:
            self._buf.append(SamplePoint(t_ms, values))

    def get_recent(self, n: int) -> list:
        """获取最近 n 个采样点"""
        with self._lock:
            n = min(n, len(self._buf))
            return list(self._buf)[-n:] if n > 0 else []

    def get_all(self) -> list:
        with self._lock:
            return list(self._buf)

    def clear(self):
        with self._lock:
            self._buf.clear()

    def __len__(self):
        with self._lock:
            return len(self._buf)


class MonitorBackend:
    """Monitor 采样后端

    为每个探针维护一个采样线程。线程安全：每探针一把锁，协调读/写变量与采样。
    """

    def __init__(self):
        # uid -> 变量列表
        self._variables: dict[str, list[MonitoredVariable]] = {}
        # uid -> 采样线程
        self._threads: dict[str, threading.Thread] = {}
        # uid -> 运行标志（Event，set=运行中）
        self._running: dict[str, threading.Event] = {}
        # uid -> 暂停标志（Event，set=未暂停；clear=已暂停）
        self._paused: dict[str, threading.Event] = {}
        # uid -> 锁（保护变量列表与采样协调）
        self._locks: dict[str, threading.Lock] = {}
        # uid -> 采样率
        self._rate_hz: dict[str, float] = {}
        # uid -> 实际采样率（每秒实际采样次数，用于诊断 HSS 性能瓶颈）
        self._actual_rate_hz: dict[str, float] = {}
        # uid -> 采样计数器与时间戳（用于计算 actual_rate）
        self._sample_counter: dict[str, int] = {}
        self._sample_counter_time: dict[str, float] = {}
        # uid -> RingBuffer
        self._ring_buffers: dict[str, RingBuffer] = {}
        # uid -> 采样落盘器（实时追加到磁盘，历史无上限、跨重启持久化）
        self._recorders: dict[str, SessionRecorder] = {}
        # uid -> ELF 符号解码器（缓存）
        self._elf_decoders: dict[str, object] = {}
        # uid -> ELF 文件句柄（保持打开以复用 decoder）
        self._elf_files: dict[str, object] = {}
        # uid -> DWARF 信息对象（elftools DwarfInfo，保持引用避免被回收）
        self._dwarf_info: dict[str, object] = {}
        # uid -> {符号名 -> 类型信息} 缓存（load_elf 时一次性构建，get_symbols 查表）
        # 类型信息: {is_array, elem_type, elem_count, elem_size}
        self._dwarf_cache: dict[str, dict] = {}
        # uid -> 已加载 ELF 文件的 mtime（用于检测文件变化提醒重载）
        self._elf_mtimes: dict[str, float] = {}
        # uid -> 已加载 ELF 文件路径（用于检测文件变化）
        self._elf_paths: dict[str, str] = {}
        # uid -> 采样起点（perf_counter）
        self._start_time: dict[str, float] = {}
        # uid -> 采样启动的系统时间（time.time，用于 CSV 导出对齐系统时间）
        self._start_wall: dict[str, float] = {}
        # uid -> 暂停起始时间（monotonic），用于恢复时消除时间间隙
        self._pause_start: dict[str, float] = {}
        # uid -> 传输模式（"swd" 轮询 / "rtt" 同步）
        self._transport: dict[str, str] = {}
        # uid -> 最近一次选择的模式；停止采样后 status 仍能还原界面选择
        self._last_transport: dict[str, str] = {}
        # uid -> RTT+ 运行信息（通道、配置状态、丢帧统计）
        self._rtt_plus: dict[str, dict] = {}
        # uid -> RTT 旧模式若使用 J-Scope 通道，记录通道索引与类型布局
        self._rtt_jscope: dict[str, dict] = {}
        # uid -> RTT 模式是否由本模块启动了 RTT 会话（True 时停止采样需一并停止）
        self._rtt_owned: dict[str, bool] = {}
        # uid -> 缓存的变量分组（排序+合并后的结构，避免每帧重复排序）
        self._vars_cache: dict[str, tuple] = {}
        # uid -> 变量列表版本号（add/remove 时递增，用于缓存失效）
        self._vars_version: dict[str, int] = {}
        # uid -> 探针传输类型缓存（"bulk" / "hid" / "unknown"），用于选择 Block 合并参数
        self._transport_type: dict[str, str] = {}
        # uid -> 流水线读取降级标志：失败一次即置 True，后续走串行读取
        # （防止"每帧尝试流水线失败 + 整批串行重读"的双倍开销导致采样率暴跌）
        self._pipeline_disabled: dict[str, bool] = {}
        # AP 对象 id -> 已写入的 CSW 值（缓存避免每帧重复写 CSW + DP SELECT）
        self._pipelined_csw: dict[int, int] = {}
        # 全局锁，保护字典操作
        self._global_lock = threading.Lock()

    # ── 采样控制 ──────────────────────────────────────────────

    def start(self, uid: str, rate_hz: float = 1000.0,
              max_points: int = 300000, transport: str = "swd") -> dict:
        """启动采样

        Args:
            rate_hz: 采样率（Hz）
            max_points: RingBuffer 容量
            transport: 传输模式
                - "swd": SWD 轮询采样（HSS 异步模式，host 主动读 RAM）
                - "rtt": RTT 同步模式（固件按节拍把采样数据写入 RTT up channel，
                  host 读取并解析数据帧）
                - "rtt_plus": RTT+ 模式（host 下发变量表，固件回传带帧头的原始值）
        """
        if transport not in ("swd", "rtt", "rtt_plus"):
            return {"success": False, "error": f"不支持的采样模式: {transport}"}

        # 互斥检查：SWD 采样与 RTT 都会直接访问 target，不能同时运行；
        # RTT 模式本身复用 rtt_backend 会话（共用上行 capture 环），不需要互斥。
        if transport == "swd":
            try:
                from core.rtt_backend import rtt_backend
                if rtt_backend.is_running(uid):
                    return {"success": False,
                            "error": "RTT 正在运行，请先停止 RTT 再启动 Monitor 采样"}
            except Exception:
                pass

        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}
        # 没有变量时不能"启动成功"：过去会返回 success 并显示运行中，但采样线程
        # 没有任何变量可读，波形永远空白，用户只会以为监控坏了。
        if not self._variables.get(uid):
            return {"success": False, "error": "未添加监控变量，请先添加变量再启动采样"}

        # 重启采样前先停旧会话（RTT 模式会一并停止旧的、由本模块启动的 RTT 会话）
        with self._global_lock:
            if uid in self._running and self._running[uid].is_set():
                self._stop_internal(uid)

        # 兜底：确保内核处于运行状态。
        # connect() 使用 init_board=False，pyOCD 在 sess.open() 阶段会 halt 内核做
        # CoreSight 发现，但因不执行 board.init() 的 resume 流程，内核会停留在 halt。
        # 此外 Flash/Commander 的 erase/verify/check_blank/read_back 等操作 halt 后
        # 也不 resume。这些都会导致固件主循环不执行、监视变量值冻结不变化。
        # Monitor 本身是非侵入运行时监控，启动采样前必须保证内核在跑。
        try:
            session.target.resume()
            event_manager.log("info", "Monitor: 启动前确认内核运行状态（resume 兜底）")
        except Exception as e:
            event_manager.log("warning", f"Monitor: 启动前 resume 内核失败（可能已在运行）: {e}")

        # RTT 模式：同步确保 rtt_backend 会话就绪后再启动采样线程。
        # 不能让采样线程异步启动：Flash 等操作会先检查 rtt_backend.is_running 再决定
        # 是否停止 RTT，若检查时会话还没建好就会被漏掉，Flash 与 RTT 扫描并发访问
        # 同一 target；同时启动失败也能直接返回错误，而不是留下"显示运行中但没采样"
        # 的悬空状态。
        rtt_owned = False
        variables = self._variables.get(uid, [])
        rtt_plus_init = None
        if transport in ("rtt", "rtt_plus"):
            try:
                from core.rtt_backend import rtt_backend
                already = rtt_backend.is_running(uid)
                result = rtt_backend.start(uid)
            except Exception as e:
                return {"success": False, "error": f"RTT 启动失败: {e}"}
            if not result.get("success"):
                return {"success": False,
                        "error": result.get("error") or "RTT 启动失败"}
            rtt_owned = not already
            jscope_rtt_init = None
            if transport == "rtt":
                from core.monitor_jscope import parse_jscope_rtt_channel
                for ch in result.get("up_channels") or []:
                    spec = parse_jscope_rtt_channel(ch.get("name"))
                    if spec is not None:
                        if len(spec.tokens) != len(variables):
                            if rtt_owned:
                                try:
                                    rtt_backend.stop(uid, "monitor")
                                except Exception:
                                    pass
                            return {
                                "success": False,
                                "error": (
                                    f"J-Scope RTT 通道 {ch.get('name')} 有 "
                                    f"{len(spec.tokens)} 个变量，但 Monitor 已添加 "
                                    f"{len(variables)} 个；请按通道顺序添加相同数量的变量"),
                            }
                        jscope_rtt_init = {
                            "spec": spec,
                            "up_idx": int(ch.get("index", 0)),
                            "rate_hz": rate_hz,
                        }
                        break
            if transport == "rtt_plus":
                try:
                    rtt_plus_init = self._rtt_plus_handshake(
                        uid, variables,
                        result.get("up_channels") or [],
                        result.get("down_channels") or [])
                except Exception as e:
                    if rtt_owned:
                        try:
                            rtt_backend.stop(uid, "monitor")
                        except Exception:
                            pass
                    return {"success": False, "error": f"RTT+ 启动失败: {e}"}

        with self._global_lock:
            self._rate_hz[uid] = rate_hz
            self._actual_rate_hz[uid] = 0.0
            self._sample_counter[uid] = 0
            self._sample_counter_time[uid] = time.perf_counter()
            self._ring_buffers[uid] = RingBuffer(max_points)
            self._transport[uid] = transport
            self._last_transport[uid] = transport
            self._rtt_owned[uid] = rtt_owned
            if rtt_plus_init is not None:
                self._rtt_plus[uid] = rtt_plus_init
            else:
                self._rtt_plus.pop(uid, None)
            if transport == "rtt":
                if jscope_rtt_init is not None:
                    self._rtt_jscope[uid] = jscope_rtt_init
                else:
                    self._rtt_jscope.pop(uid, None)
            else:
                self._rtt_jscope.pop(uid, None)
            # 新采样会话：重置流水线降级标志，给流水线读取一次机会
            self._pipeline_disabled.pop(uid, None)
            # 清空 CSW 缓存：确保新会话首帧重写 CSW（其他探针受影响也仅多写一次，无害）
            self._pipelined_csw.clear()
            running = threading.Event()
            running.set()
            self._running[uid] = running
            paused = threading.Event()
            paused.set()  # 初始未暂停
            self._paused[uid] = paused
            self._locks[uid] = threading.Lock()
            self._start_time[uid] = time.perf_counter()
            self._start_wall[uid] = time.time()  # 记录采样启动系统时间（CSV 导出用）

        # 创建会话录制器：本次采样的数据实时顺序落盘（变量集固定，变量增删时轮转文件）
        try:
            rec = self._recorders.get(uid)
            if rec is None:
                rec = SessionRecorder(SESSION_DIR, uid)
                self._recorders[uid] = rec
            rec.open_session(variables)
        except OSError as e:
            logger.warning(f"Monitor: 采样落盘初始化失败，本次会话不落盘: {e}")
        event_manager.log("info",
                          f"Monitor: 启动采样 (rate={rate_hz}Hz, vars={len(variables)}, "
                          f"transport={transport}, probe_transport={self._get_transport_type(uid)})")
        event_manager.emit("monitor.started", {
            "uid": uid,
            "rate_hz": rate_hz,
            "transport": transport,
            "variables": [self._var_to_dict(v) for v in variables],
        })

        # 按 transport 分派采样线程：rtt 走 RTT 同步解析循环，否则走 SWD 轮询循环
        if transport == "rtt":
            target_loop = self._rtt_sample_loop
            loop_args = (uid,)
        elif transport == "rtt_plus":
            if rtt_plus_init.get("protocol") == "jscope":
                target_loop = self._jscope_rtt_plus_sample_loop
            else:
                target_loop = self._rtt_plus_sample_loop
            loop_args = (uid, rtt_plus_init["start_cursor"])
        else:
            target_loop = self._sample_loop
            loop_args = (uid,)

        thread = threading.Thread(target=target_loop, args=loop_args, daemon=True,
                                  name=f"monitor-{uid[:8]}")
        with self._global_lock:
            self._threads[uid] = thread
        thread.start()

        result = {"success": True, "rate_hz": rate_hz, "transport": transport}
        if rtt_plus_init is not None:
            result["rtt_plus"] = self._public_rtt_plus_info(uid)
        return result

    def stop(self, uid: str) -> dict:
        """停止采样"""
        with self._global_lock:
            self._stop_internal(uid)
        event_manager.log("info", "Monitor: 采样已停止")
        event_manager.emit("monitor.stopped", {"uid": uid, "reason": "user"})
        return {"success": True}

    def _stop_internal(self, uid: str):
        """内部停止（不加锁，调用方持有全局锁）

        关键：先通知线程退出并等待其结束，再清理共享字典。
        若先 pop 字典再 clear running，采样线程可能在 _start_time 被 pop 后
        仍读取到默认值 t0，产生 t_ms=0 的异常样本，导致波形横向回到起点。
        """
        # 1) 先通知采样线程退出
        running = self._running.get(uid)
        if running:
            running.clear()
        # 2) 等待线程退出（此时线程仍能读到正确的 _start_time 等共享状态）
        thread = self._threads.get(uid)
        if thread:
            thread.join(timeout=2)
        # 3) 线程已退出，安全清理所有共享字典
        self._running.pop(uid, None)
        self._threads.pop(uid, None)
        self._paused.pop(uid, None)
        self._locks.pop(uid, None)
        self._rate_hz.pop(uid, None)
        self._start_time.pop(uid, None)
        self._pause_start.pop(uid, None)
        self._transport.pop(uid, None)
        self._rtt_jscope.pop(uid, None)
        # 保留 ring_buffer 供回看，直到下次 start 或探针断开
        # RTT 模式：线程退出时已停止本模块启动的 RTT 会话（复用他人会话则保留）
        self._rtt_owned.pop(uid, None)

    def pause(self, uid: str):
        """暂停采样（Flash/Commander 操作前调用）

        采样线程保持运行但跳过实际读取，保留会话状态。
        记录暂停起始时间，供 resume() 消除时间间隙。
        """
        paused = self._paused.get(uid)
        if paused and paused.is_set():
            paused.clear()
            self._pause_start[uid] = time.perf_counter()
            event_manager.emit("monitor.info", {
                "uid": uid, "paused": True, "reason": "flash/commander 操作",
            })

    def resume(self, uid: str):
        """恢复采样

        调整 _start_time 以消除暂停期间的时间间隙，使恢复后采样时间戳
        连续递进（对标 JScope：暂停不推进时间轴）。

        关键：必须先更新 start_time，再解除暂停标志。
        若先 paused.set() 再更新 start_time，采样线程可能在 start_time
        更新前读取旧值，产生包含暂停时长的时间戳，导致时间间隙和值畸变。
        """
        paused = self._paused.get(uid)
        if paused and not paused.is_set():
            # 1) 先调整 start_time，消除暂停期间的时间间隙
            #    这样恢复后的 t_ms = (now - start_time) * 1000 不包含暂停时长
            pause_start = self._pause_start.pop(uid, None)
            if pause_start is not None:
                pause_duration = time.perf_counter() - pause_start
                start_time = self._start_time.get(uid)
                if start_time is not None:
                    self._start_time[uid] = start_time + pause_duration
            # 2) 再解除暂停标志，此时 start_time 已更新，采样线程读到的是正确值
            paused.set()
            event_manager.emit("monitor.info", {"uid": uid, "paused": False})

    def pause_during(self, uid: str):
        """上下文管理器：在 Flash/Commander 等独占操作期间自动暂停/恢复采样

        用法：
            with monitor_backend.pause_during(uid):
                await asyncio.to_thread(backend.erase, ...)
        """
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            was_running = self.is_running(uid)
            if was_running and not self.is_paused(uid):
                self.pause(uid)
                try:
                    yield
                finally:
                    self.resume(uid)
            else:
                yield

        return _ctx()

    def is_running(self, uid: str) -> bool:
        running = self._running.get(uid)
        return running is not None and running.is_set()

    def is_paused(self, uid: str) -> bool:
        paused = self._paused.get(uid)
        return paused is not None and not paused.is_set()

    def get_transport(self, uid: str) -> Optional[str]:
        """当前采样模式（"swd" / "rtt" / "rtt_plus"）；未采样返回 None。"""
        return self._transport.get(uid)

    # ── 目标设备控制（Run/Halt/Reset）─────────────────────────
    # 直接操作 session.target，不暂停采样线程。
    # Run/Halt/Reset 是毫秒级操作，采样线程的 SWD 读取有错误恢复机制，
    # 短暂冲突由采样线程的 consecutive_errors 退避处理。

    def run_target(self, uid: str) -> dict:
        """运行目标内核（resume）"""
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}
        try:
            session.target.resume()
            probe_registry.clear_halt(uid)
            event_manager.log("info", f"Monitor: 目标内核已运行 (run)")
            return {"success": True, "state": "running"}
        except Exception as e:
            event_manager.log("warning", f"Monitor: run 目标失败: {e}")
            return {"success": False, "error": str(e)}

    def halt_target(self, uid: str) -> dict:
        """暂停目标内核（halt）"""
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}
        try:
            session.target.halt()
            probe_registry.acquire_halt(uid, "monitor")
            event_manager.log("info", f"Monitor: 目标内核已暂停 (halt)")
            return {"success": True, "state": "halted"}
        except Exception as e:
            event_manager.log("warning", f"Monitor: halt 目标失败: {e}")
            return {"success": False, "error": str(e)}

    def reset_target(self, uid: str, run: bool = True) -> dict:
        """复位目标芯片

        Args:
            run: True=复位后运行，False=复位后保持 halt
        """
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}
        try:
            if run:
                session.target.reset(reset_type=None)
                session.target.resume()
                probe_registry.clear_halt(uid)
            else:
                # reset() 在部分目标上会复位后自动运行；--no-run 必须显式 halt，
                # 否则状态与返回值（halted）不一致。
                session.target.reset_and_halt()
                probe_registry.acquire_halt(uid, "monitor")
            event_manager.log("info",
                              f"Monitor: 目标已复位 (reset, run={run})")
            state = "running" if run else "halted"
            return {"success": True, "state": state}
        except Exception as e:
            event_manager.log("warning", f"Monitor: reset 目标失败: {e}")
            return {"success": False, "error": str(e)}

    def get_core_state(self, uid: str) -> dict:
        """查询目标内核状态"""
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接", "state": "unknown"}
        try:
            from pyocd.core.target import Target
            state = session.target.get_state()
            if state == Target.State.RUNNING:
                return {"success": True, "state": "running"}
            elif state == Target.State.HALTED:
                return {"success": True, "state": "halted"}
            else:
                return {"success": True, "state": str(state).lower()}
        except Exception as e:
            return {"success": False, "error": str(e), "state": "unknown"}

    # ── 采样循环 ──────────────────────────────────────────────

    def _sample_loop(self, uid: str):
        """采样线程主循环

        按固定频率批量读取所有变量，推送到前端并写入 RingBuffer。
        """
        rate = self._rate_hz.get(uid, 1000.0)
        interval = 1.0 / rate if rate > 0 else 0.01
        # 推送批量阈值：随采样率动态放大，把 WS 消息数控制在 ~rate/batch 条/秒
        # （5kHz -> 100 条/s，1kHz -> 20 条/s），减少 JSON 序列化与前端消息处理开销
        push_batch = max(PUSH_BATCH, int(rate // 50))
        consecutive_errors = 0
        pending_samples: list = []  # 批量推送缓冲
        last_t_ms = 0.0  # 上一个采样点时间戳，确保严格单调递增（uPlot 要求）
        last_state_check = 0.0
        last_halted = False

        while True:
            running = self._running.get(uid)
            if running is None or not running.is_set():
                break

            lock = self._locks.get(uid)
            if lock is None:
                break

            # 探针已断开
            if not backend.is_connected(uid):
                event_manager.emit("monitor.stopped", {"uid": uid, "reason": "disconnected"})
                break

            t0 = time.perf_counter()

            # 内核暂停时变量值不会变化（波形是一条直线），但此前没有任何提示，
            # 用户会以为 Monitor 坏了。这里每秒探测一次内核状态，只在状态切换时
            # 提示一次：暂停 → 警告；恢复运行 → 信息。
            if t0 - last_state_check >= 1.0:
                last_state_check = t0
                halted = False
                try:
                    sess = backend._get_session(uid)
                    halted = bool(sess is not None and sess.target.is_halted())
                except Exception:
                    halted = False
                if halted and not last_halted:
                    # 区分「哪个子系统主动暂停」与「目标自行停下」：前者是 Zone/RTT/CLI
                    # 的用户操作，后者多为断点命中 / 复位 / Flash 操作，提示语需要不同。
                    owners: set[str] = set()
                    pc_text = ""
                    try:
                        owners = probe_registry.halted_by(uid)
                    except Exception:
                        pass
                    try:
                        sess2 = backend._get_session(uid)
                        if sess2 is not None:
                            pc = int(sess2.target.selected_core_or_raise.read_core_register("pc")) & ~1
                            pc_text = f" PC=0x{pc:08x}"
                    except Exception:
                        pass
                    if owners:
                        who = "/".join(sorted(owners))
                        message = (f"目标内核被 {who} 暂停，采样值不会变化。"
                                   f"请恢复运行后继续观测。")
                    else:
                        message = ("目标内核已暂停（非 Monitor 主动暂停），采样值不会变化。"
                                   "可能命中断点 / 刚做过复位或 Flash 操作，请点击 Run 恢复运行。")
                    event_manager.log(
                        "warning",
                        f"Monitor: 目标内核已暂停{pc_text}，采样值不会变化 "
                        f"(owners={sorted(owners) or 'none'}, probe {uid[:16]})",
                    )
                    event_manager.emit("monitor.warning", {"uid": uid, "message": message})
                elif last_halted and not halted:
                    event_manager.log(
                        "info", f"Monitor: 目标内核已恢复运行 (probe {uid[:16]})")
                last_halted = halted

            # 暂停状态：跳过采样但保持线程存活
            paused = self._paused.get(uid)
            if paused is not None and not paused.is_set():
                time.sleep(min(0.1, interval))
                continue

            try:
                with lock:
                    values = self._read_variables(uid)

                if values:
                    start_t = self._start_time.get(uid, t0)
                    t_ms = (t0 - start_t) * 1000.0
                    # 确保时间戳严格单调递增（uPlot 要求）
                    # 防止暂停/恢复时序不精确导致时间戳回退
                    if t_ms <= last_t_ms:
                        t_ms = last_t_ms + 0.001  # 向前推进 1μs
                    last_t_ms = t_ms
                    self._commit_sample(uid, t_ms, values, pending_samples)

                    # 批量推送，降低 WS 消息数（阈值随采样率动态放大）
                    if len(pending_samples) >= push_batch:
                        self._emit_samples(uid, pending_samples)
                        pending_samples.clear()

                consecutive_errors = 0
            except Exception as e:
                consecutive_errors += 1
                if consecutive_errors <= 3:
                    logger.warning(f"Monitor sample error (#{consecutive_errors}): {e}")
                if consecutive_errors == 1:
                    event_manager.emit("monitor.error", {"uid": uid, "error": str(e)})
                time.sleep(min(MAX_BACKOFF, interval * (2 ** consecutive_errors)))
                continue

            # 精确间隔控制：混合节流（先 sleep 大部分时间，最后忙等微调）
            # Windows 上 time.sleep 最小精度约 1ms，直接 sleep(interval-elapsed) 会把
            # 每帧额外撑长 ~1ms（实测设定 1kHz 只剩 ~500Hz）；忙等消除该精度损耗，
            # 让实际采样率贴近读取硬上限。
            elapsed = time.perf_counter() - t0
            sleep_time = interval - elapsed
            if sleep_time > 0:
                if sleep_time > 0.002:
                    time.sleep(sleep_time - 0.001)
                while time.perf_counter() - t0 < interval:
                    pass

        # 线程退出前刷出残留样本
        if pending_samples:
            self._emit_samples(uid, pending_samples)
        # 落盘文件 flush + 关闭（文件保留供历史读取/CSV 导出）
        rec = self._recorders.get(uid)
        if rec is not None:
            try:
                rec.close()
            except OSError as e:
                logger.warning(f"Monitor: 落盘文件关闭失败: {e}")
        event_manager.log("info", f"Monitor: 采样线程退出 (probe {uid[:16]})")

    def _commit_sample(self, uid: str, t_ms: float, values: list,
                       pending_samples: list) -> None:
        """Store one sample for all transports: RingBuffer, recorder, WS, rates.

        ``values`` uses the WS shape [{"id": ..., "value": ...}, ...].
        """
        if not values:
            return
        values_map = {item["id"]: item["value"] for item in values}
        sample = {"t_ms": t_ms, "values": values}
        pending_samples.append(sample)

        cnt = self._sample_counter.get(uid, 0) + 1
        self._sample_counter[uid] = cnt
        now = time.perf_counter()
        last_t = self._sample_counter_time.get(uid, now)
        elapsed = now - last_t
        if elapsed >= 1.0:
            self._actual_rate_hz[uid] = cnt / elapsed
            self._sample_counter[uid] = 0
            self._sample_counter_time[uid] = now

        rb = self._ring_buffers.get(uid)
        if rb is not None:
            rb.push(t_ms, values_map)
        rec = self._recorders.get(uid)
        if rec is not None:
            try:
                rec.append(t_ms, values_map)
            except OSError as e:
                logger.warning(f"Monitor: 落盘写入失败: {e}")

    @staticmethod
    def _wait_rtt_capture(rtt_backend, uid: str, cursor: int,
                          timeout: float = 0.05, paused: bool = False) -> None:
        if paused:
            time.sleep(min(timeout, 0.01))
            return
        wait = getattr(rtt_backend, "wait_capture", None)
        if callable(wait):
            try:
                wait(uid, cursor, timeout)
                return
            except Exception:
                pass
        # Fake/older backends have no condition variable; keep a tiny yield so
        # threads and tests cannot spin at 100% CPU.
        time.sleep(min(timeout, 0.002))

    def _read_variables(self, uid: str) -> list:
        """批量读取所有变量

        按地址排序后合并邻近变量为批量读取，减少 SWD 事务。
        优化：
        - 缓存排序+分组结果，变量列表未变更时复用（避免每帧重复排序）
        - 跨 Block 流水线读取：多个分组的 DAP 命令一次性打包发出（减少 USB 往返）
        - 失败自动回退到逐组串行读取（read_memory_block32/block8），保证兼容性
        关键：直接用 session.target 读取，绝不 halt。
        """
        variables = self._variables.get(uid, [])
        if not variables:
            return []

        session = backend._get_session(uid)
        if not session:
            return []
        target = session.target

        max_bytes = self._block_max_bytes(uid)

        # 检查缓存：变量列表未变更时复用已排序+分组的结构
        current_version = self._vars_version.get(uid, 0)
        cached = self._vars_cache.get(uid)
        if cached is None or cached[0] != current_version:
            sorted_vars = sorted(variables, key=lambda v: v.address)
            groups = self._build_read_groups(sorted_vars, max_bytes)
            self._vars_cache[uid] = (current_version, groups)
        else:
            groups = cached[1]

        # 仅 Bulk (CMSIS-DAP v2/WinUSB) 探针启用流水线：
        # - HID 探针 pipeline_depth=1，命令本就是逐条往返，流水线无收益还可能引入风险
        # - 流水线此前失败过则降级为串行（避免每帧重试+重读的双倍开销）
        transport = self._get_transport_type(uid)
        if transport != "bulk" or self._pipeline_disabled.get(uid):
            return self._read_variables_serial(target, groups)

        results: list = []
        try:
            raw_map = self._pipelined_read(target, groups)
            for group in groups:
                raw = self._group_words_to_raw(raw_map, group)
                for v in group['vars']:
                    offset = v.address - group['start']
                    val_bytes = raw[offset:offset + v.size]
                    if len(val_bytes) < v.size:
                        continue
                    value = self._decode(val_bytes, v.type)
                    results.append({"id": v.id, "value": value})
        except Exception as e:
            # 流水线失败（个别探针兼容性问题等）：降级为串行读取并禁止重试，
            # 保证最差性能回到改动前，而不是每帧"失败+整批重读"拖垮采样率
            logger.warning(
                f"Monitor pipelined read failed, disable pipelining for probe "
                f"{uid[:16]}: {e}"
            )
            event_manager.log("warning",
                              f"Monitor: 流水线读取失败，已降级为串行读取 ({e})")
            self._pipeline_disabled[uid] = True
            results = self._read_variables_serial(target, groups)

        return results

    def _pipelined_read(self, target, groups: list) -> dict:
        """跨 Block 流水线读取：将多个 Block 的 DAP 命令一次打包发出

        借鉴 plink 的 _pipelined_batch_read：
        - 直接操作 AP/DP 层（比 target 层更底层，跳过 CortexM 的事务边界）
        - 依赖 pyOCD deferred transfers（连接时 cmsis_dap.deferred_transfers=True），
          命令先缓冲进 _crnt_cmd，一次 flush() 才真正发送
        - 效果：N 个 Block 串行 N 次 USB 往返 -> 一次往返（Bulk V2 下 pipeline_depth=6+）
        - 按 MEM-AP auto-increment 页边界（默认 1KB）拆分，防止 TAR 自增跨页读错
          （与 pyOCD _read_memory_block32 内部 _read_block32_page 行为一致）

        注意：曾尝试单 AP 目标走 probe 层直连（跳过 dp._select_ap）以省 Python 开销，
        实测引入偶发"读 0"毛刺（probe 层不管理 DP SELECT/APSEL，pyocd 内部
        SELECT 状态变化时读到错误 AP 的 DRW），且无性能收益（USB 往返占大头），
        已彻底弃用，统一走 dp 层。

        返回 {page_addr: raw_bytes}，key 为每个子页的起始地址。
        """
        # 获取 MEM-AP：标准 CortexM target 暴露 .ap；CoreSightTarget 直接子类
        # （如 APM32F407xG 等 CMSIS-Pack/自定义 target）没有 .ap，但有 .first_ap
        ap = getattr(target, 'ap', None)
        if ap is None:
            ap = getattr(target, 'first_ap', None)
        if ap is None:
            raise AttributeError(
                f"target {type(target).__name__} has no accessible AP"
            )
        dp = ap.dp
        ap_base = ap.address.address + getattr(ap, '_reg_offset', 0)
        page_size = getattr(ap, 'auto_increment_page_size', 0x400)

        # 无任何数据要读时直接返回（不写 CSW，避免空转）
        total_words = sum(g['length'] for g in groups) // 4
        if total_words <= 0:
            return {}

        # 1. 设置 CSW 为 32 位传输（保留原 CSW 其余控制位）
        #    缓存已写入值：CSW 一旦设好就保持不变，每帧重复写会多一次 AP 写 + DP SELECT。
        #    CSW 走 dp 层写：确保首次同时完成 APSEL 选择（probe 层不管理 APSEL）。
        csw = getattr(ap, '_csw', DEFAULT_CSW_VALUE) | CSW_SIZE32
        ap_key = id(ap)
        if self._pipelined_csw.get(ap_key) != csw:
            dp.write_ap(ap_base + MEM_AP_CSW, csw)
            dp.flush()
            self._pipelined_csw[ap_key] = csw

        # 2. 排队写 TAR/DRW 统一走 dp 层（曾尝试 probe 直连，见函数 docstring，
        #    因偶发读 0 毛刺且无性能收益已弃用）
        # 3. 为每个 Block（按页拆分子块）排队：写 TAR + 批量读 DRW（延迟执行）
        deferred = []  # [(page_addr, word_count, callback)]
        for group in groups:
            start = group['start']
            end = start + group['length']
            addr = start
            while addr < end:
                page_avail = page_size - (addr & (page_size - 1))
                chunk = min(page_avail, end - addr)
                word_count = chunk // 4
                if word_count > 0:
                    dp.write_ap(ap_base + MEM_AP_TAR, addr)
                    cb = dp.read_ap_multiple(
                        ap_base + MEM_AP_DRW, word_count, now=False)
                    deferred.append((addr, word_count, cb))
                addr += chunk

        if not deferred:
            return {}

        # 4. 一次 flush，同时发出所有命令
        dp.flush()

        # 5. 逐个取回结果，组装为字节序列
        raw_map = {}
        for addr, word_count, cb in deferred:
            raw_map[addr] = array.array('I', cb()).tobytes()
        return raw_map

    @staticmethod
    def _group_words_to_raw(raw_map: dict, group: dict) -> bytes:
        """将分组对应的各子页原始字节按地址顺序拼接"""
        start = group['start']
        length = group['length']
        out = bytearray()
        addr = start
        end = start + length
        while addr < end:
            raw = raw_map.get(addr)
            if raw is None:
                return b""
            out += raw
            addr += len(raw)
        return bytes(out[:length])

    def _read_variables_serial(self, target, groups: list) -> list:
        """逐组串行读取（流水线失败时的回退路径）"""
        results: list = []
        for group in groups:
            start_addr = group['start']
            length = group['length']
            group_vars = group['vars']

            try:
                # 4字节对齐时用 block32（比 block8 快 2-3 倍），否则回退 block8
                if start_addr % 4 == 0 and length % 4 == 0:
                    words = target.read_memory_block32(start_addr, length // 4)
                    raw = array.array('I', words).tobytes()
                else:
                    raw = bytes(target.read_memory_block8(start_addr, length))

                for v in group_vars:
                    offset = v.address - start_addr
                    val_bytes = raw[offset:offset + v.size]
                    if len(val_bytes) < v.size:
                        continue
                    value = self._decode(val_bytes, v.type)
                    results.append({"id": v.id, "value": value})
            except Exception as e:
                logger.debug(f"Monitor read failed @0x{start_addr:08X}: {e}")
                raise
        return results

    def _get_transport_type(self, uid: str) -> str:
        """检测探针传输类型（bulk/hid/unknown），用于选择 Block 合并参数。带缓存。

        - bulk:  CMSIS-DAP v2 (WinUSB bulk)，单包可携带多个 DAP 命令
        - hid:   CMSIS-DAP v1 (HID)
        """
        cached = self._transport_type.get(uid)
        if cached:
            return cached
        t = "unknown"
        try:
            session = backend._get_session(uid)
            if session is not None:
                probe = getattr(session, 'probe', None)
                link = getattr(probe, '_link', None)
                interface = getattr(link, '_interface', None)
                if interface is not None:
                    t = "bulk" if getattr(interface, 'is_bulk', False) else "hid"
        except Exception:
            t = "unknown"
        self._transport_type[uid] = t
        return t

    def _block_max_bytes(self, uid: str) -> int:
        """按探针传输类型返回 Block 覆盖字节上限"""
        transport = self._get_transport_type(uid)
        if transport == "bulk":
            return BLOCK_MAX_BYTES_BULK
        if transport == "hid":
            return BLOCK_MAX_BYTES_HID
        return BLOCK_MAX_BYTES_DEFAULT

    def _build_read_groups(self, sorted_vars: list, max_bytes: int) -> list:
        """将已排序的变量合并为读取组，返回 [{start, length, vars}, ...]

        合并条件（借鉴 plink 聚合读取引擎）：
        - gap <= MERGE_GAP（64KB）：相邻变量不因间距拆块（带宽换时间）
        - 覆盖字节数 <= max_bytes：按传输类型限制单块大小
        - payload_ratio >= MIN_PAYLOAD_RATIO：有效字节占比不足时拆块
        返回的 start 向下对齐 4、length 向上对齐 4（保证 32 位传输可用）。
        """
        groups = []
        i = 0
        n = len(sorted_vars)
        while i < n:
            # 合并邻近变量为一组
            j = i
            raw_start = sorted_vars[i].address
            raw_end = sorted_vars[i].address + sorted_vars[i].size
            while j + 1 < n:
                gap = sorted_vars[j + 1].address - raw_end
                if gap > MERGE_GAP:
                    break
                candidate_end = max(raw_end,
                                    sorted_vars[j + 1].address + sorted_vars[j + 1].size)
                if candidate_end - raw_start > max_bytes:
                    break
                # 有效载荷比检查：避免为稀疏变量读取大段无关 RAM
                payload = sum(v.size for v in sorted_vars[i:j + 2])
                covered = candidate_end - raw_start
                if covered > 0 and payload / covered < MIN_PAYLOAD_RATIO:
                    break
                j += 1
                raw_end = candidate_end

            # 32 位对齐（block32 比 block8 快 2-3 倍，流水线也要求 32 位对齐）
            start_addr = raw_start & ~3
            aligned_end = (raw_end + 3) & ~3
            groups.append({
                'start': start_addr,
                'length': aligned_end - start_addr,
                'vars': sorted_vars[i:j + 1],
            })
            i = j + 1
        return groups

    def _decode(self, raw: bytes, var_type: str):
        """按数据类型解码原始字节（小端）"""
        fmt, _ = TYPE_MAP.get(var_type, ("<I", 4))
        try:
            return struct.unpack(fmt, raw)[0]
        except struct.error:
            return None

    def _emit_samples(self, uid: str, samples: list):
        """批量推送采样点到前端（结构减重：ids 只发一次，时间戳/值改为数组）

        旧格式：{"uid", "samples": [{t_ms, values: [{id, value}]}]}
        新格式：{"uid", "ids": [...], "t": [t_ms...], "v": [[value...]...]}
          - ids: 本批次变量 id 列表（每帧 values 顺序一致时只发一次）
          - t:   本批次各采样点相对时间戳
          - v:   值矩阵，v[i][j] = 第 i 个采样点中 ids[j] 的值
        变量中途增删时按 id 序列拆分为多个子批次，保证每个子批次内 ids 一致。
        """
        # 按变量 id 序列分组（同一批次内变量增删时拆批，保证子批次内 ids 一致）
        sub_batches: list = []  # [{ids, samples}]
        cur_ids: tuple | None = None
        for s in samples:
            ids = tuple(v["id"] for v in s["values"])
            # 不能用空 tuple 当"初始值"：values 为空的采样点（如变量表为空时）
            # 会与初始值相等而跳过建批，随后 sub_batches[-1] 越界。
            if cur_ids is None or ids != cur_ids:
                sub_batches.append({"ids": ids, "samples": []})
                cur_ids = ids
            sub_batches[-1]["samples"].append(s)

        for batch in sub_batches:
            if not batch["ids"]:
                continue
            event_manager.emit("monitor.sample", {
                "uid": uid,
                "ids": list(batch["ids"]),
                "t": [s["t_ms"] for s in batch["samples"]],
                "v": [[v["value"] for v in s["values"]] for s in batch["samples"]],
            })

    # ── RTT+ 配置握手与采样循环 ────────────────────────────────

    @staticmethod
    def _channel_index(channels: list, name: str):
        for ch in channels:
            if ch.get("name") == name:
                return int(ch.get("index", -1))
        return None

    @staticmethod
    def _channel_names(channels: list) -> str:
        return ", ".join(str(ch.get("name", "")) for ch in channels) or "(none)"

    def _send_rtt_bytes(self, uid: str, channel: int, data: bytes,
                        timeout: float = 0.5) -> tuple[bool, str]:
        """Write all bytes to a down channel, tolerating partial RTT writes."""
        from core.rtt_backend import rtt_backend

        offset = 0
        deadline = time.monotonic() + timeout
        while offset < len(data):
            res = rtt_backend.send(uid, data[offset:], channel)
            if not res.get("success"):
                return False, res.get("error") or "RTT 下行通道写入失败"
            written = max(0, int(res.get("bytes_written") or 0))
            if written:
                offset += min(written, len(data) - offset)
                continue
            if time.monotonic() >= deadline:
                return False, "RTT 下行通道写入超时（固件未读取配置）"
            time.sleep(0.002)
        return True, ""

    def _rtt_plus_handshake(self, uid: str, variables: list,
                            up_channels: list, down_channels: list) -> dict:
        """Send the variable table and wait for its RTT+ config ACK."""
        from core.rtt_backend import rtt_backend

        jscope_up = self._channel_index(up_channels, JSCOPE_RTT_PLUS_DATA_CHANNEL)
        jscope_down = self._channel_index(down_channels, JSCOPE_RTT_PLUS_CONFIG_CHANNEL)
        if jscope_up is not None or jscope_down is not None:
            if jscope_up is None or jscope_down is None:
                missing = []
                if jscope_up is None:
                    missing.append(f"up `{JSCOPE_RTT_PLUS_DATA_CHANNEL}`")
                if jscope_down is None:
                    missing.append(f"down `{JSCOPE_RTT_PLUS_CONFIG_CHANNEL}`")
                raise RuntimeError(
                    "缺少 J-Scope RTT+ 通道 " + " / ".join(missing)
                    + f"；up=[{self._channel_names(up_channels)}]"
                    + f" down=[{self._channel_names(down_channels)}]")
            return self._jscope_rtt_plus_handshake(
                uid, variables, jscope_up, jscope_down)

        up_idx = self._channel_index(up_channels, DATA_CHANNEL_NAME)
        down_idx = self._channel_index(down_channels, CONFIG_CHANNEL_NAME)
        if up_idx is None or down_idx is None:
            missing = []
            if up_idx is None:
                missing.append(f"up `{DATA_CHANNEL_NAME}`")
            if down_idx is None:
                missing.append(f"down `{CONFIG_CHANNEL_NAME}`")
            raise RuntimeError(
                "缺少 RTT+ 通道 " + " / ".join(missing)
                + f"；up=[{self._channel_names(up_channels)}]"
                + f" down=[{self._channel_names(down_channels)}]")

        sizes = []
        types = []
        entries = []
        for var in variables:
            if var.type not in TYPE_MAP or var.size not in (1, 2, 4):
                raise RuntimeError(
                    f"RTT+ 不支持变量 {var.name} 的类型/大小 ({var.type}/{var.size})")
            entries.append((var.address, var.size))
            sizes.append(var.size)
            types.append(var.type)

        config_seq = 1
        frame = encode_config(entries, seq=config_seq)
        start_cursor = int(
            rtt_backend.get_capture_stats(uid).get("next_seq") or 0)
        ok, error = self._send_rtt_bytes(uid, down_idx, frame)
        if not ok:
            raise RuntimeError(error)

        stream = FrameStream(sizes)
        deadline = time.monotonic() + 1.0
        cursor = start_cursor
        while time.monotonic() < deadline:
            res = rtt_backend.read_capture(uid, since=cursor, channel=up_idx)
            if not res.get("success"):
                raise RuntimeError(res.get("error") or "RTT 上行读取失败")
            if res.get("session_reset"):
                raise RuntimeError("RTT 会话已重置")
            res_cursor = int(res.get("cursor") or cursor)
            for chunk in res.get("chunks") or []:
                try:
                    data = base64.b64decode(chunk.get("data") or "")
                except Exception:
                    continue
                frames = stream.feed(data)
                for pos, ack in enumerate(frames):
                    if ack.type == TYPE_CONFIG_ACK and ack.seq == config_seq:
                        status = ack.payload[0] if ack.payload else 255
                        if status != 0:
                            raise RuntimeError(
                                f"固件拒绝 RTT+ 变量表 (status={status})")
                        # Old frames may still sit in the target ring from a
                        # previous Monitor session. Resume right after this
                        # ACK, carrying only bytes/frames after it.
                        ack_seq = int(chunk.get("seq") or 0)
                        start_after_ack = (ack_seq + 1) if ack_seq else res_cursor
                        return {
                            "configured": True,
                            "data_channel": DATA_CHANNEL_NAME,
                            "config_channel": CONFIG_CHANNEL_NAME,
                            "up_channel_index": up_idx,
                            "down_channel_index": down_idx,
                            "sizes": sizes,
                            "types": types,
                            "start_cursor": start_after_ack,
                            "stream": stream,
                            "pending_frames": frames[pos + 1:],
                            "missing_frames": 0,
                            "malformed_frames": 0,
                            "discarded_bytes": 0,
                            "backward_jumps": 0,
                            "capture_lost_bytes": 0,
                            "last_error": None,
                        }
            new_cursor = res_cursor
            if not res.get("chunks") and new_cursor == cursor:
                time.sleep(0.01)
            cursor = new_cursor
        raise TimeoutError("等待 RTT+ 配置应答超时（1 s）")

    def _drain_rtt_channel(self, uid: str, channel: int,
                           max_wait: float = 0.08,
                           quiet: float = 0.015) -> int:
        """Discard already-buffered RTT bytes before a fixed-frame handshake."""
        from core.rtt_backend import rtt_backend

        cursor = 0
        now = time.monotonic()
        deadline = now + max_wait
        quiet_until = now + quiet
        while time.monotonic() < deadline:
            res = rtt_backend.read_capture(uid, since=cursor, channel=channel)
            if not res.get("success"):
                break
            new_cursor = int(res.get("cursor") or cursor)
            now = time.monotonic()
            if new_cursor != cursor:
                cursor = new_cursor
                quiet_until = now + quiet
            if now >= quiet_until:
                break
            time.sleep(0.005)
        return cursor

    def _jscope_rtt_plus_handshake(self, uid: str, variables: list,
                                   up_idx: int, down_idx: int) -> dict:
        """J-Scope RTT-Plus: raw symbol table + 256-byte zero reply."""
        from core.rtt_backend import rtt_backend
        import base64

        entries = [(int(v.address), int(v.size)) for v in variables]
        frame = encode_rtt_plus_config(entries)
        # Old samples may still be in the target RTT ring from an earlier
        # session; drain them before sending the new symbol table.
        cursor = self._drain_rtt_channel(uid, up_idx)
        ok, error = self._send_rtt_bytes(uid, down_idx, frame)
        if not ok:
            raise RuntimeError(error)

        acc = bytearray()
        deadline = time.monotonic() + 1.0
        zero_reply = b"\0" * JSCOPE_RTT_PLUS_REPLY_SIZE
        while time.monotonic() < deadline:
            res = rtt_backend.read_capture(uid, since=cursor, channel=up_idx)
            if not res.get("success"):
                raise RuntimeError(res.get("error") or "RTT 上行读取失败")
            if res.get("session_reset"):
                raise RuntimeError("RTT 会话已重置")
            for chunk in res.get("chunks") or []:
                try:
                    data = base64.b64decode(chunk.get("data") or "")
                except Exception:
                    continue
                acc.extend(data)
                pos = acc.find(zero_reply)
                if pos >= 0:
                    good, message = parse_rtt_plus_reply(bytes(acc[pos:pos + 256]))
                    if not good:
                        raise RuntimeError(f"J-Scope RTT+ 配置失败: {message}")
                    tail = bytes(acc[pos + 256:])
                    chunk_seq = int(chunk.get("seq") or 0)
                    start_after = (chunk_seq + 1) if chunk_seq else int(
                        res.get("cursor") or cursor)
                    sizes = [int(v.size) for v in variables]
                    types = [v.type for v in variables]
                    return {
                        "configured": True,
                        "protocol": "jscope",
                        "data_channel": JSCOPE_RTT_PLUS_DATA_CHANNEL,
                        "config_channel": JSCOPE_RTT_PLUS_CONFIG_CHANNEL,
                        "up_channel_index": up_idx,
                        "down_channel_index": down_idx,
                        "sizes": sizes,
                        "types": types,
                        "start_cursor": start_after,
                        "pending_bytes": tail,
                        "missing_frames": 0,
                        "malformed_frames": 0,
                        "discarded_bytes": 0,
                        "backward_jumps": 0,
                        "capture_lost_bytes": 0,
                        "last_error": None,
                    }
            new_cursor = int(res.get("cursor") or cursor)
            if not res.get("chunks") and new_cursor == cursor:
                time.sleep(0.01)
            cursor = new_cursor
        if len(acc) >= JSCOPE_RTT_PLUS_REPLY_SIZE:
            first = bytes(acc[:JSCOPE_RTT_PLUS_REPLY_SIZE])
            # Only surface a firmware text error when the reply really looks like
            # a text reply. Stale RTT sample bytes must not leak binary garbage
            # into the UI error message.
            if 32 <= first[0] <= 126 and b"\0" in first:
                good, message = parse_rtt_plus_reply(first)
                if not good:
                    raise RuntimeError(f"J-Scope RTT+ 配置失败: {message}")
        raise TimeoutError(
            "等待 J-Scope RTT+ 配置应答超时（1 s）；请确认固件已实现 "
            "JScope_Data_t/JScope_Config 协议、ELF 与已烧录固件一致，"
            "并已复位运行目标")

    def _public_rtt_plus_info(self, uid: str):
        info = self._rtt_plus.get(uid)
        if info is None:
            return None
        return {
            "configured": bool(info.get("configured")),
            "data_channel": info.get("data_channel"),
            "config_channel": info.get("config_channel"),
            "missing_frames": int(info.get("missing_frames", 0)),
            "malformed_frames": int(info.get("malformed_frames", 0)),
            "discarded_bytes": int(info.get("discarded_bytes", 0)),
            "backward_jumps": int(info.get("backward_jumps", 0)),
            "capture_lost_bytes": int(info.get("capture_lost_bytes", 0)),
            "last_error": info.get("last_error"),
        }

    def _jscope_rtt_plus_sample_loop(self, uid: str, start_cursor: int):
        """Consume fixed-width J-Scope RTT-Plus samples (no header/seq)."""
        from core.rtt_backend import rtt_backend
        import base64

        info = self._rtt_plus.get(uid)
        if info is None:
            return
        owned = bool(self._rtt_owned.get(uid, False))
        variables = list(self._variables.get(uid, []))
        var_ids = [v.id for v in variables]
        types = list(info["types"])
        stream = JScopeRttPlusStream(types)
        timeline = SampleTimeline()
        pending_samples: list = []
        cursor = start_cursor
        seq = 0

        def consume(frames):
            nonlocal seq
            for timestamp_raw, decoded in frames:
                t_us, _missing = timeline.push(seq, timestamp_raw)
                seq += 1
                values = [
                    {"id": var_id, "value": value}
                    for var_id, value in zip(var_ids, decoded)
                ]
                self._commit_sample(uid, t_us / 1000.0, values, pending_samples)

        initial = bytes(info.pop("pending_bytes", b""))
        if initial:
            consume(stream.feed(initial))
        try:
            while True:
                running = self._running.get(uid)
                if running is None or not running.is_set():
                    break
                if not backend.is_connected(uid):
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "disconnected"})
                    break
                paused = self._paused.get(uid)
                is_paused = paused is not None and not paused.is_set()
                res = rtt_backend.read_capture(
                    uid, since=cursor, channel=info["up_channel_index"])
                if not res.get("success"):
                    info["last_error"] = res.get("error") or "RTT 上行读取失败"
                    if running is not None:
                        running.clear()
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "rtt_stopped"})
                    break
                if res.get("session_reset"):
                    info["last_error"] = "RTT 会话已重置"
                    if running is not None:
                        running.clear()
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "rtt_stopped"})
                    break
                if res.get("lost"):
                    info["capture_lost_bytes"] = max(
                        int(info.get("capture_lost_bytes", 0)),
                        int(res.get("dropped_bytes") or 0))
                    event_manager.log(
                        "warning",
                        f"Monitor J-Scope RTT+: 上行 capture 已覆盖部分数据 "
                        f"(dropped={res.get('dropped_bytes')}B)")
                for chunk in res.get("chunks") or []:
                    try:
                        data = base64.b64decode(chunk.get("data") or "")
                    except Exception:
                        continue
                    frames = stream.feed(data)
                    if not is_paused:
                        consume(frames)
                cursor = int(res.get("cursor") or cursor)
                info["missing_frames"] = 0
                info["backward_jumps"] = timeline.backward_jumps
                info["malformed_frames"] = stream.malformed_frames
                info["discarded_bytes"] = stream.discarded_bytes
                if len(pending_samples) >= PUSH_BATCH:
                    self._emit_samples(uid, pending_samples)
                    pending_samples.clear()
                if not res.get("running"):
                    if running is not None:
                        running.clear()
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "rtt_stopped"})
                    break
                if not res.get("truncated"):
                    self._wait_rtt_capture(
                        rtt_backend, uid, cursor, 0.05, is_paused)
            if pending_samples:
                self._emit_samples(uid, pending_samples)
            event_manager.log(
                "info", f"Monitor J-Scope RTT+: 采样线程退出 (probe {uid[:16]})")
        except Exception as e:
            logger.exception("Monitor J-Scope RTT+ sample loop failed")
            running_evt = self._running.get(uid)
            if running_evt is not None:
                running_evt.clear()
            event_manager.emit("monitor.error", {"uid": uid, "error": str(e)})
        finally:
            if owned:
                try:
                    rtt_backend.stop(uid, "monitor")
                except Exception:
                    pass
            self._rtt_owned.pop(uid, None)
            rec = self._recorders.get(uid)
            if rec is not None:
                try:
                    rec.close()
                except OSError as e:
                    logger.warning(f"Monitor: 落盘文件关闭失败: {e}")

    def _rtt_plus_sample_loop(self, uid: str, start_cursor: int):
        from core.rtt_backend import rtt_backend

        info = self._rtt_plus.get(uid)
        if info is None:
            return
        owned = bool(self._rtt_owned.get(uid, False))
        variables = list(self._variables.get(uid, []))
        var_ids = [v.id for v in variables]
        types = list(info["types"])
        sizes = list(info["sizes"])
        stream = info.pop("stream", None) or FrameStream(sizes)
        initial_frames = info.pop("pending_frames", [])
        timeline = SampleTimeline()
        pending_samples: list = []
        cursor = start_cursor
        was_paused = False

        def consume_frames(frames):
            for frame in frames:
                if frame.type != TYPE_SAMPLE:
                    continue
                timestamp_raw, decoded = decode_sample(frame, types)
                t_us, missing = timeline.push(frame.seq, timestamp_raw)
                if missing:
                    event_manager.log(
                        "warning",
                        f"Monitor RTT+: 丢失 {missing} 个采样帧 "
                        f"(seq gap at {frame.seq})")
                values = [
                    {"id": var_id, "value": value}
                    for var_id, value in zip(var_ids, decoded)
                ]
                self._commit_sample(
                    uid, t_us / 1000.0, values, pending_samples)

        consume_frames(initial_frames)
        try:
            while True:
                running = self._running.get(uid)
                if running is None or not running.is_set():
                    break
                if not backend.is_connected(uid):
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "disconnected"})
                    break

                paused = self._paused.get(uid)
                is_paused = paused is not None and not paused.is_set()
                if is_paused and not was_paused:
                    # Keep draining the RTT capture so the target is not
                    # blocked; resume on a frame boundary at the next frame.
                    stream = FrameStream(sizes)
                    timeline = SampleTimeline()
                    event_manager.log("info", "Monitor RTT+: 暂停采样，排空并丢弃数据")
                was_paused = is_paused

                res = rtt_backend.read_capture(
                    uid, since=cursor, channel=info["up_channel_index"])
                if not res.get("success"):
                    info["last_error"] = res.get("error") or "RTT 上行读取失败"
                    if running is not None:
                        running.clear()
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "rtt_stopped"})
                    break
                if res.get("session_reset"):
                    info["last_error"] = "RTT 会话已重置"
                    if running is not None:
                        running.clear()
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "rtt_stopped"})
                    break
                if res.get("lost"):
                    info["capture_lost_bytes"] = max(
                        int(info.get("capture_lost_bytes", 0)),
                        int(res.get("dropped_bytes") or 0))
                    event_manager.log(
                        "warning",
                        f"Monitor RTT+: 上行 capture 已覆盖部分数据 "
                        f"(dropped={res.get('dropped_bytes')}B)，尝试按帧重同步")

                if not is_paused:
                    for chunk in res.get("chunks") or []:
                        try:
                            data = base64.b64decode(chunk.get("data") or "")
                        except Exception:
                            continue
                        consume_frames(stream.feed(data))
                    info["missing_frames"] = timeline.missing_frames
                    info["backward_jumps"] = timeline.backward_jumps
                    info["malformed_frames"] = stream.malformed_frames
                    info["discarded_bytes"] = stream.discarded_bytes
                    if len(pending_samples) >= PUSH_BATCH:
                        self._emit_samples(uid, pending_samples)
                        pending_samples.clear()

                cursor = int(res.get("cursor") or cursor)
                if not res.get("running"):
                    if running is not None:
                        running.clear()
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "rtt_stopped"})
                    break
                if not res.get("truncated"):
                    self._wait_rtt_capture(
                        rtt_backend, uid, cursor, 0.05, is_paused)

            if pending_samples:
                self._emit_samples(uid, pending_samples)
            event_manager.log("info",
                              f"Monitor RTT+: 采样线程退出 (probe {uid[:16]})")
        except Exception as e:
            logger.exception("Monitor RTT+ sample loop failed")
            info["last_error"] = str(e)
            running_evt = self._running.get(uid)
            if running_evt is not None:
                running_evt.clear()
            event_manager.emit("monitor.error", {"uid": uid, "error": str(e)})
        finally:
            info["configured"] = False
            info["missing_frames"] = timeline.missing_frames
            info["malformed_frames"] = stream.malformed_frames
            info["discarded_bytes"] = stream.discarded_bytes
            info["backward_jumps"] = timeline.backward_jumps
            if owned:
                try:
                    rtt_backend.stop(uid, "monitor")
                except Exception:
                    pass
            self._rtt_owned.pop(uid, None)
            rec = self._recorders.get(uid)
            if rec is not None:
                try:
                    rec.close()
                except OSError as e:
                    logger.warning(f"Monitor: 落盘文件关闭失败: {e}")

    # ── RTT 同步采样循环 ──────────────────────────────────────

    def _rtt_sample_loop(self, uid: str):
        """RTT 同步模式采样线程（数据源：rtt_backend 的上行 capture 环）

        固件侧集成 SEGGER_RTT，按采样节拍把采样数据写入 RTT up channel 0，
        host 侧读取原始字节流并按帧格式解析为 SamplePoint，推 RingBuffer + emit。

        数据帧格式（小端）::

            [t_ms:u32][n:u8][{var_id:u8, value:f32} * n]

        - t_ms:   相对采样起点的毫秒时间戳（由固件填写）
        - n:      本帧变量个数（0-255）
        - var_id: 变量索引（0-255，对应 variables 列表顺序，固件按此顺序写）
        - value:  该变量的浮点值（所有类型统一按 float 传输）

        变量 id 映射：RTT 模式下用 variables 列表顺序作为 id (0,1,2...)，
        解析时映射回 MonitoredVariable.id。

        数据通路：本线程不再自己搜索控制块/直读通道，而是启动（或复用）
        ``rtt_backend`` 会话，按 seq 游标从共享 capture 环读取 channel 0：

        - RTT 读取只有一个消费者（rtt_backend 轮询线程），不会双读把帧拆散；
        - Monitor 与 RTT 页面可以同时查看同一份数据；
        - 控制块搜索、复位恢复、固件切换检测全部复用 RTT 侧已有逻辑。
        """
        from core.rtt_backend import rtt_backend

        # 会话由 start() 同步建立：True=本模块启动（停止采样时一并停止），
        # False=复用 RTT 页面/CLI 已有会话（停止采样后保持运行）。
        owned = bool(self._rtt_owned.get(uid, False))
        jinfo = self._rtt_jscope.get(uid)
        jstream = (
            JScopeRttStream(jinfo["spec"], rate_hz=float(jinfo.get("rate_hz") or 1000.0))
            if jinfo is not None else None
        )
        jvariables = list(self._variables.get(uid, [])) if jinfo is not None else []
        up_idx = int(jinfo["up_idx"]) if jinfo is not None else 0
        # 帧解析缓冲：不完整帧缓存剩余字节等下一批
        buf = bytearray()
        pending_samples: list = []
        # 复用已有会话时从当前末尾开始，避免把历史日志当成本次采样帧重放
        cursor = 0 if owned else int(
            rtt_backend.get_capture_stats(uid).get("next_seq") or 0)
        try:
            if not backend._get_session(uid):
                event_manager.emit("monitor.error",
                                   {"uid": uid, "error": "探针未连接"})
                return

            event_manager.log(
                "info",
                f"Monitor RTT: 开始采样 "
                f"(up channel {up_idx}"
                f"{', J-Scope' if jinfo is not None else ''}, owned={owned})")

            while True:
                running = self._running.get(uid)
                if running is None or not running.is_set():
                    break
                if not backend.is_connected(uid):
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "disconnected"})
                    break

                # 暂停时仍排空 capture 并按帧消费，只是不提交样本；否则固件
                # 可能因上行缓冲满而阻塞，恢复后也无法保证旧帧边界对齐。
                paused = self._paused.get(uid)
                is_paused = paused is not None and not paused.is_set()

                res = rtt_backend.read_capture(uid, since=cursor, channel=up_idx)
                if not res.get("success"):
                    # capture 已被清理（断开/重启），采样无法继续
                    running.clear()
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "rtt_stopped"})
                    break

                for chunk in res.get("chunks") or []:
                    try:
                        data = base64.b64decode(chunk.get("data") or "")
                    except Exception:
                        continue
                    if jstream is not None:
                        frames = jstream.feed(data)
                        if not is_paused:
                            for t_ms, vals in frames:
                                values = [
                                    {"id": var.id, "value": value}
                                    for var, value in zip(jvariables, vals)
                                ]
                                self._commit_sample(
                                    uid, t_ms, values, pending_samples)
                    else:
                        buf.extend(data)
                if jstream is None and buf:
                    self._parse_rtt_frames(
                        uid, buf, pending_samples, commit=not is_paused)
                cursor = int(res.get("cursor") or cursor)

                if res.get("lost"):
                    event_manager.log(
                        "warning",
                        f"Monitor RTT: 上行缓存已覆盖部分数据 "
                        f"（dropped={res.get('dropped_bytes')}B），采样时间轴可能不连续")

                # 批量推送，降低 WS 消息数
                if len(pending_samples) >= PUSH_BATCH:
                    self._emit_samples(uid, pending_samples)
                    pending_samples.clear()

                if not res.get("running"):
                    # 其它模块停止了 RTT（如 Flash 前置停止）：采样无法继续
                    running.clear()
                    event_manager.emit("monitor.stopped",
                                       {"uid": uid, "reason": "rtt_stopped"})
                    break

                if not res.get("truncated"):
                    self._wait_rtt_capture(
                        rtt_backend, uid, cursor, 0.05, is_paused)

            # 线程退出前：尝试解析残留缓冲并刷出未推送样本
            if jstream is None and buf:
                self._parse_rtt_frames(uid, buf, pending_samples)
            if pending_samples:
                self._emit_samples(uid, pending_samples)

            event_manager.log("info",
                              f"Monitor RTT: 采样线程退出 (probe {uid[:16]})")
        except Exception as e:
            logger.exception("Monitor RTT sample loop failed")
            # 线程异常退出后状态必须回到"未运行"，否则 /monitor/status 会一直显示
            # running 而实际没有采样（Flash 也检测不到可停止的 RTT 会话）。
            running_evt = self._running.get(uid)
            if running_evt is not None:
                running_evt.clear()
            event_manager.emit("monitor.error", {"uid": uid, "error": str(e)})
        finally:
            # 只停止本线程启动的 RTT 会话；复用他人会话时保持原样
            if owned:
                try:
                    rtt_backend.stop(uid, "monitor")
                except Exception:
                    pass
            self._rtt_owned.pop(uid, None)
            # 落盘文件 flush + 关闭（文件保留供历史读取/CSV 导出）
            rec = self._recorders.get(uid)
            if rec is not None:
                try:
                    rec.close()
                except OSError as e:
                    logger.warning(f"Monitor: 落盘文件关闭失败: {e}")

    def _parse_rtt_frames(self, uid: str, buf: bytearray,
                          pending_samples: list, commit: bool = True):
        """从字节缓冲区解析 RTT 数据帧

        帧格式（小端）：``[t_ms:u32][n:u8][{var_id:u8, value:f32} * n]``
        最小帧长 5 字节（n=0），完整帧长 5 + 5*n 字节。
        帧不完整时保留在 buf 中等待下一批数据补齐。
        每个完整帧转为 SamplePoint：写 RingBuffer + 加入 pending_samples 批量推送。

        变量 id 映射：RTT 模式下用 variables 列表顺序作为 id (0,1,2...)，
        解析时把 var_id（固件写的顺序索引）映射回 MonitoredVariable.id。
        """
        # 顺序索引 -> MonitoredVariable.id（每次按当前变量列表重建，支持运行时增删）
        variables = self._variables.get(uid, [])
        id_map = {i: v.id for i, v in enumerate(variables)}

        while len(buf) >= 5:
            t_ms_raw = struct.unpack_from("<I", buf, 0)[0]
            n = buf[4]
            frame_len = 5 + 5 * n
            if len(buf) < frame_len:
                # 帧不完整，等待更多数据
                break

            values: list = []
            offset = 5
            for _ in range(n):
                var_idx = buf[offset]
                value = struct.unpack_from("<f", buf, offset + 1)[0]
                offset += 5
                real_id = id_map.get(var_idx)
                if real_id is not None:
                    values.append({"id": real_id, "value": value})

            t_ms = float(t_ms_raw)
            if commit:
                self._commit_sample(uid, t_ms, values, pending_samples)

            # 消费已解析帧
            del buf[:frame_len]

    # ── 变量管理 ──────────────────────────────────────────────

    def add_variable(self, uid: str, name: str, address: int, var_type: str,
                     remark: str = "", refresh_sec: float = 0,
                     elem_index: Optional[int] = None) -> dict:
        """添加监视变量

        Args:
            name: 变量名（数组元素时为原数组名，实际显示名会追加 [elem_index]）
            address: 变量地址（数组元素时为数组基地址）
            var_type: 数据类型 int8/uint8/int16/uint16/int32/uint32/float；
                      数组元素时传元素类型
            remark: 用户备注
            refresh_sec: 独立刷新周期（0=跟随全局采样率）
            elem_index: 数组元素索引。传入时实际地址 = address + elem_index * elem_size，
                        监视变量名变为 name[elem_index]，type/size 用元素类型/大小；
                        不传则按标量处理。
        """
        if var_type not in TYPE_MAP:
            return {"success": False, "error": f"不支持的数据类型: {var_type}"}
        if self.is_running(uid) and self._transport.get(uid) in ("rtt", "rtt_plus"):
            return {"success": False,
                    "error": "RTT/RTT+ 采样运行中不能增删变量，请先停止采样"}
        _, elem_size = TYPE_MAP[var_type]

        # 数组元素：计算实际地址与显示名，type/size 用元素类型/大小
        if elem_index is not None:
            real_address = address + elem_index * elem_size
            display_name = f"{name}[{elem_index}]"
            size = elem_size
        else:
            real_address = address
            display_name = name
            size = elem_size

        # 探针已连接时探测地址可读性（一次读，失败则拒绝添加）
        session = backend._get_session(uid)
        if session:
            try:
                session.target.read_memory_block8(real_address, size)
            except Exception as e:
                return {"success": False,
                        "error": f"地址 0x{real_address:08X} 不可读: {e}"}
        # 探针未连接时跳过探测（允许先配置变量再连接）

        import uuid
        var_id = uuid.uuid4().hex[:12]
        var = MonitoredVariable(
            id=var_id, name=display_name, address=real_address, type=var_type,
            size=size, remark=remark, refresh_sec=refresh_sec,
        )

        with self._global_lock:
            self._variables.setdefault(uid, []).append(var)
            self._vars_version[uid] = self._vars_version.get(uid, 0) + 1
            self._sync_recorder_vars(uid)

        return {"success": True, "variable": self._var_to_dict(var)}

    def remove_variable(self, uid: str, var_id: str) -> dict:
        if self.is_running(uid) and self._transport.get(uid) in ("rtt", "rtt_plus"):
            return {"success": False,
                    "error": "RTT/RTT+ 采样运行中不能增删变量，请先停止采样"}
        with self._global_lock:
            vars_list = self._variables.get(uid, [])
            before = len(vars_list)
            self._variables[uid] = [v for v in vars_list if v.id != var_id]
            removed = before - len(self._variables[uid])
            if removed:
                self._vars_version[uid] = self._vars_version.get(uid, 0) + 1
                self._sync_recorder_vars(uid)
        return {"success": removed > 0}

    def _sync_recorder_vars(self, uid: str):
        """采样运行中变量集变化：同步到落盘器（轮转新文件写新 Header）。
        调用方须持有 _global_lock。"""
        rec = self._recorders.get(uid)
        running = self._running.get(uid)
        if rec is None or running is None or not running.is_set():
            return
        try:
            rec.sync_variables(self._variables.get(uid, []))
        except OSError as e:
            logger.warning(f"Monitor: 落盘变量轮转失败: {e}")

    def get_variables(self, uid: str) -> list:
        with self._global_lock:
            return [self._var_to_dict(v) for v in self._variables.get(uid, [])]

    def write_variable(self, uid: str, var_id: str, value: int) -> dict:
        """写入变量值到目标内存（P1：实时改参）"""
        with self._global_lock:
            var = next((v for v in self._variables.get(uid, []) if v.id == var_id), None)
        if not var:
            return {"success": False, "error": "变量不存在"}

        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}

        try:
            fmt, size = TYPE_MAP[var.type]
            # 数值钳制到类型范围
            packed = struct.pack(fmt, value)
            session.target.write_memory_block8(var.address, list(packed))
            return {"success": True}
        except Exception as e:
            return {"success": False, "error": str(e)}

    # ── ELF 符号解析 ──────────────────────────────────────────────

    def load_elf(self, uid: str, path: str) -> dict:
        """加载 ELF/AXF 文件，构建符号解码器

        复用 pyOCD 的 ElfSymbolDecoder（python/pyocd/debug/elf/decoder.py）。
        同时解析 DWARF 信息，构建 {符号名 -> 类型信息} 缓存供 get_symbols 查表，
        识别数组类型与元素信息。
        """
        try:
            from elftools.elf.elffile import ELFFile
            from pyocd.debug.elf.decoder import ElfSymbolDecoder

            # 关闭旧文件句柄
            old_file = self._elf_files.pop(uid, None)
            if old_file:
                try:
                    old_file.close()
                except Exception:
                    pass
            # 清理旧的 DWARF 缓存（重新加载时重建）
            self._dwarf_info.pop(uid, None)
            self._dwarf_cache.pop(uid, None)

            f = open(path, "rb")
            elf = ELFFile(f)
            decoder = ElfSymbolDecoder(elf)

            # 解析 DWARF（若有），一次性构建 {符号名 -> 类型信息} 缓存。
            # DWARF 遍历较慢，在 load_elf 时构建一次，get_symbols 直接查表。
            try:
                if elf.has_dwarf_info():
                    dwarfinfo = elf.get_dwarf_info()
                    self._dwarf_info[uid] = dwarfinfo
                    self._dwarf_cache[uid] = self._build_dwarf_cache(dwarfinfo)
                    event_manager.log(
                        "info",
                        f"Monitor: DWARF 已解析，"
                        f"{len(self._dwarf_cache[uid])} 个全局变量类型缓存")
                else:
                    self._dwarf_cache[uid] = {}
                    event_manager.log("info",
                                      "Monitor: ELF 无 DWARF 信息，类型按 size 猜测")
            except Exception as e:
                # DWARF 解析失败不影响主流程，回退到 size 猜测
                logger.warning(f"Monitor: DWARF 解析失败，回退到 size 猜测: {e}")
                self._dwarf_cache[uid] = {}

            with self._global_lock:
                self._elf_decoders[uid] = decoder
                self._elf_files[uid] = f
                # 记录 mtime 与路径，供 check_elf_changed 检测文件变化
                import os
                self._elf_paths[uid] = path
                try:
                    self._elf_mtimes[uid] = os.path.getmtime(path)
                except OSError:
                    self._elf_mtimes[uid] = 0.0

            # 统计变量符号数
            var_count = sum(
                1 for info in decoder.symbol_dict.values()
                if info.type == "STT_OBJECT"
            )
            event_manager.log("info",
                              f"Monitor: ELF 已加载 ({path}), {var_count} 个变量符号")
            return {"success": True, "symbol_count": var_count, "path": path}
        except Exception as e:
            logger.exception("ELF load failed")
            return {"success": False, "error": str(e)}

    def get_symbols(self, uid: str, filter_str: str = "",
                    sym_type: str = "object", page: int = 1,
                    page_size: int = 200) -> dict:
        """查询符号列表（分页）

        Args:
            filter_str: 名称模糊过滤
            sym_type: "object"=仅变量, "func"=仅函数, "all"=全部
            page: 页码（1-based）
            page_size: 每页条数

        每个符号字段：
            name, address, size（整个符号大小）, type（数组时为元素类型，向后兼容），
            is_array, elem_type, elem_count, elem_size, source_file（源文件名）。
        DWARF 解析失败或未命中时回退到按 size 猜测，is_array=False，
        source_file 为 "unknown"。
        """
        decoder = self._elf_decoders.get(uid)
        if not decoder:
            return {"success": False, "error": "未加载 ELF 文件"}

        dwarf_cache = self._dwarf_cache.get(uid, {})

        # 过滤
        symbols = []
        for name, info in decoder.symbol_dict.items():
            if sym_type == "object" and info.type != "STT_OBJECT":
                continue
            if sym_type == "func" and info.type != "STT_FUNC":
                continue
            if filter_str and filter_str.lower() not in name.lower():
                continue

            # 优先用 DWARF 类型信息；未命中或类型解析失败回退到 size 猜测
            ti = dwarf_cache.get(name)
            source_file = ti.get("source_file", "unknown") if ti is not None else "unknown"
            if ti is not None and "is_array" in ti:
                # 类型解析成功
                is_array = bool(ti["is_array"])
                elem_type = ti["elem_type"]
                elem_count = int(ti["elem_count"])
                elem_size = int(ti["elem_size"])
                # 数组时 type 设为 elem_type，size 仍为整个符号大小（向后兼容）
                sym_type_str = elem_type
                is_guess = False
            else:
                # 无 DWARF 或类型解析失败：回退 size 猜测，但仍保留 source_file
                is_array = False
                elem_type = self._type_from_symbol(info)
                elem_count = 1
                elem_size = info.size if info.size else TYPE_MAP[elem_type][1]
                sym_type_str = elem_type
                is_guess = False
                # 保守猜测数组：无调试信息且 size >= 16、能被 4 整除的大符号，
                # 按 uint32 数组展示（嵌入式常量表最常见；size=8 的符号可能是
                # struct/double/函数指针等，不猜以免误导）。元素类型可能不准确，
                # 以 is_guess=True 标记供前端提示。
                if info.size and info.size >= 16 and info.size % 4 == 0:
                    is_array = True
                    elem_type = "uint32"
                    elem_count = info.size // 4
                    elem_size = 4
                    is_guess = True

            symbols.append({
                "name": name,
                "address": info.address,
                "size": info.size,
                "type": sym_type_str,
                "is_array": is_array,
                "elem_type": elem_type,
                "elem_count": elem_count,
                "elem_size": elem_size,
                "source_file": source_file,
                "is_guess": is_guess,
            })

        # 排序：按地址
        symbols.sort(key=lambda s: s["address"])

        total = len(symbols)
        start = (page - 1) * page_size
        end = start + page_size
        page_items = symbols[start:end]

        return {
            "success": True,
            "symbols": page_items,
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def _type_from_symbol(self, info) -> str:
        """从符号信息推断 Monitor 数据类型

        DWARF 详细类型信息需要解析 DIE，这里按 size 简单映射，
        默认按有符号处理（用户可在 UI 修正为 unsigned）。
        """
        size = info.size
        if size == 1:
            return "int8"
        if size == 2:
            return "int16"
        if size == 4:
            return "int32"  # 也可能是 float，用户可在 UI 切换
        return "int32"

    # ── DWARF 类型解析 ──────────────────────────────────────────

    def _build_dwarf_cache(self, dwarfinfo) -> dict:
        """遍历 DWARF，构建 {符号名 -> 类型信息} 缓存

        一次性遍历所有 CU 的 DIE，先建 {offset -> DIE} 索引以便解析 DW_AT_type
        引用，再收集全局变量（DW_TAG_variable，直接隶属于 CU）的类型信息。

        每个变量额外存 source_file：取 CU 顶层 DIE 的 DW_AT_name（源文件名），
        取不到则 "unknown"，供前端按文件分组展示。

        Returns:
            {name: {is_array, elem_type, elem_count, elem_size, source_file}}
        """
        # 第一遍：建立 offset -> DIE 索引（用于解析 DW_AT_type 引用）
        die_by_offset: dict[int, object] = {}
        for cu in dwarfinfo.iter_CUs():
            for die in cu.iter_DIEs():
                die_by_offset[die.offset] = (die, cu)

        # 第二遍：收集全局变量类型
        cache: dict[str, dict] = {}
        for cu in dwarfinfo.iter_CUs():
            # 取 CU 对应的源文件名（顶层 DIE 的 DW_AT_name），失败回退 "unknown"
            try:
                top_die = cu.get_top_DIE()
                cu_name_attr = top_die.attributes.get("DW_AT_name")
                if cu_name_attr is not None:
                    cu_name = cu_name_attr.value
                    if isinstance(cu_name, bytes):
                        cu_name = cu_name.decode("utf-8", errors="replace")
                else:
                    cu_name = "unknown"
            except Exception:
                cu_name = "unknown"

            for die in cu.iter_DIEs():
                if die.tag != "DW_TAG_variable":
                    continue
                # 仅处理全局变量（直接隶属于 CU 的变量，跳过函数内局部变量）
                parent = die.get_parent()
                if parent is None or parent.tag != "DW_TAG_compile_unit":
                    continue
                name_attr = die.attributes.get("DW_AT_name")
                if name_attr is None:
                    continue
                name = name_attr.value
                if isinstance(name, bytes):
                    name = name.decode("utf-8", errors="replace")
                # 单个符号解析失败不影响其他符号
                try:
                    ti = self._resolve_var_type(die, die_by_offset, cu)
                    if ti is not None:
                        # 类型解析成功：在类型信息基础上追加 source_file
                        cache[name] = {**ti, "source_file": cu_name}
                    else:
                        # 类型解析失败（如 struct/union/pointer/无 DW_AT_type）：
                        # 仍记录 source_file，类型字段留空，get_symbols 时走 size 猜测回退。
                        # 这样即使类型不可解析，变量仍能按源文件分组显示。
                        cache[name] = {"source_file": cu_name}
                except Exception as e:
                    logger.debug(f"Monitor: DWARF 解析符号 {name} 失败: {e}")
        return cache

    def _follow_type_ref(self, die, die_by_offset: dict, cu):
        """沿 DW_AT_type 引用解析到目标 DIE

        根据 form 判断偏移是绝对（DW_FORM_ref_addr）还是相对 CU（ref4 等）。
        """
        type_attr = die.attributes.get("DW_AT_type")
        if type_attr is None:
            return None
        ref = type_attr.value
        if type_attr.form == "DW_FORM_ref_addr":
            # 绝对偏移
            entry = die_by_offset.get(ref)
        else:
            # 相对 CU 头的偏移
            entry = die_by_offset.get(cu.cu_offset + ref)
        return entry[0] if entry is not None else None

    def _resolve_to_base_type(self, type_die, die_by_offset: dict, cu, depth: int = 0):
        """沿 typedef/const/volatile/restrict 链解析到 DW_TAG_base_type

        返回 base_type DIE 或 None。depth 防止异常循环引用。
        """
        if depth > 16 or type_die is None:
            return None
        if type_die.tag == "DW_TAG_base_type":
            return type_die
        if type_die.tag in ("DW_TAG_typedef", "DW_TAG_const_type",
                            "DW_TAG_volatile_type", "DW_TAG_restrict_type"):
            next_die = self._follow_type_ref(type_die, die_by_offset, cu)
            return self._resolve_to_base_type(next_die, die_by_offset, cu, depth + 1)
        # 非链式节点（如 pointer/struct），无法归约为 base_type
        return None

    def _base_type_to_monitor(self, base_die) -> Optional[str]:
        """将 DW_TAG_base_type DIE 映射为 Monitor 数据类型字符串

        DW_AT_encoding:
            DW_ATE_signed = 0x05 -> int
            DW_ATE_unsigned = 0x07 -> uint
            DW_ATE_float = 0x04 -> float
        结合 DW_AT_byte_size 决定具体 int8/16/32 或 float。
        """
        if base_die is None or base_die.tag != "DW_TAG_base_type":
            return None
        enc_attr = base_die.attributes.get("DW_AT_encoding")
        size_attr = base_die.attributes.get("DW_AT_byte_size")
        if enc_attr is None or size_attr is None:
            return None
        enc = enc_attr.value
        bs = size_attr.value
        if enc == 0x05:        # DW_ATE_signed
            if bs == 1:
                return "int8"
            if bs == 2:
                return "int16"
            if bs == 4:
                return "int32"
        elif enc == 0x06:      # DW_ATE_signed_char
            if bs == 1:
                return "int8"
        elif enc == 0x07:      # DW_ATE_unsigned
            if bs == 1:
                return "uint8"
            if bs == 2:
                return "uint16"
            if bs == 4:
                return "uint32"
        elif enc == 0x08:      # DW_ATE_unsigned_char（GCC 对 char/uint8_t 数组用此编码）
            if bs == 1:
                return "uint8"
        elif enc == 0x04:      # DW_ATE_float
            if bs == 4:
                return "float"
            if bs == 8:
                # double 归并为 float（Monitor 暂不支持 double）
                return "float"
        return None

    def _resolve_var_type(self, var_die, die_by_offset: dict, cu) -> Optional[dict]:
        """解析变量 DIE 的类型信息

        沿类型链查找：
            - DW_TAG_array_type：取元素类型与 subrange 元素个数，is_array=True
            - DW_TAG_base_type（或经 typedef/const 链归约）：标量，is_array=False
        Returns:
            {is_array, elem_type, elem_count, elem_size} 或 None（无法解析）
        """
        current = self._follow_type_ref(var_die, die_by_offset, cu)
        seen = set()
        while current is not None and current.offset not in seen:
            seen.add(current.offset)

            if current.tag == "DW_TAG_array_type":
                # 元素类型 = array_type 的 DW_AT_type，归约到 base_type
                elem_die = self._follow_type_ref(current, die_by_offset, cu)
                base_die = self._resolve_to_base_type(elem_die, die_by_offset, cu)
                if base_die is None:
                    return None
                elem_type = self._base_type_to_monitor(base_die)
                if elem_type is None:
                    return None
                _, elem_size = TYPE_MAP[elem_type]
                # 元素个数：取 DW_TAG_subrange_type 的 DW_AT_upper_bound+1
                # 或 DW_AT_count
                count = 1
                for child in current.iter_children():
                    if child.tag == "DW_TAG_subrange_type":
                        cnt_attr = child.attributes.get("DW_AT_count")
                        ub_attr = child.attributes.get("DW_AT_upper_bound")
                        if cnt_attr is not None:
                            try:
                                count = int(cnt_attr.value)
                            except Exception:
                                count = 1
                        elif ub_attr is not None:
                            try:
                                count = int(ub_attr.value) + 1
                            except Exception:
                                count = 1
                        break
                return {
                    "is_array": True,
                    "elem_type": elem_type,
                    "elem_count": count,
                    "elem_size": elem_size,
                }

            if current.tag in ("DW_TAG_typedef", "DW_TAG_const_type",
                               "DW_TAG_volatile_type", "DW_TAG_restrict_type"):
                current = self._follow_type_ref(current, die_by_offset, cu)
                continue

            # 标量：归约到 base_type
            base_die = (current if current.tag == "DW_TAG_base_type"
                        else self._resolve_to_base_type(current, die_by_offset, cu))
            if base_die is None:
                return None
            elem_type = self._base_type_to_monitor(base_die)
            if elem_type is None:
                return None
            _, elem_size = TYPE_MAP[elem_type]
            return {
                "is_array": False,
                "elem_type": elem_type,
                "elem_count": 1,
                "elem_size": elem_size,
            }
        return None

    # ── 录制导出 ──────────────────────────────────────────────

    def export_csv(self, uid: str, mode: str = "all",
                   recent_seconds: float | None = None,
                   start_ms: float | None = None,
                   end_ms: float | None = None) -> dict:
        """导出采样数据为 CSV 字符串（数据源：优先落盘文件，无上限）

        t_ms 为相对采样起点的毫秒时间戳；额外提供"time"列（系统时间，
        由采样启动时刻 + t_ms 换算），便于与外部工具/日志按时间对齐。

        时间范围（mode）：
        - all     ：全部数据（默认）
        - recent  ：最近 N 秒（recent_seconds，按最新采样点向前推算）
        - custom  ：自定义区间 [start_ms, end_ms]（相对采样起点，ms）

        无落盘时回退 RingBuffer（旧路径，受容量上限）。
        """
        import datetime as _dt

        variables = self._variables.get(uid, [])
        if not variables:
            return {"success": False, "error": "无录制数据"}

        # 换算 t_ms 过滤范围
        t_start = t_end = None
        if mode == "recent" and recent_seconds:
            latest = None
            rec = self._recorders.get(uid)
            if rec is not None:
                latest = rec.latest_t_ms()
            if latest is None:
                rb = self._ring_buffers.get(uid)
                if rb and len(rb) > 0:
                    latest = rb.get_all()[-1].t_ms
            if latest is not None:
                t_end = latest
                t_start = max(0.0, latest - float(recent_seconds) * 1000.0)
        elif mode == "custom":
            if start_ms is not None:
                t_start = max(0.0, float(start_ms))
            if end_ms is not None:
                t_end = float(end_ms)

        start_wall = self._start_wall.get(uid)

        lines = ["t_ms,time," + ",".join(v.name for v in variables)]
        rec = self._recorders.get(uid)
        if rec is not None:
            # 落盘数据（分段，每段变量集可能不同；统一按当前变量列表输出列，
            # 段内缺失的变量留空，保证表头一致）
            segments = rec.read_range(t_start, t_end)
            for seg in segments:
                for t_ms, values in seg["samples"]:
                    row = [f"{t_ms:.3f}"]
                    if start_wall is not None:
                        wt = _dt.datetime.fromtimestamp(start_wall + t_ms / 1000.0)
                        row.append(wt.strftime("%H:%M:%S.") + f"{wt.microsecond // 1000:03d}")
                    else:
                        row.append("")
                    for v in variables:
                        val = values.get(v.id)
                        row.append(str(val) if val is not None else "")
                    lines.append(",".join(row))
        else:
            # 回退 RingBuffer（无落盘）
            rb = self._ring_buffers.get(uid)
            if not rb:
                return {"success": False, "error": "无录制数据"}
            var_map = {v.id: v for v in variables}
            for pt in rb.get_all():
                if t_start is not None and pt.t_ms < t_start:
                    continue
                if t_end is not None and pt.t_ms > t_end:
                    continue
                row = [f"{pt.t_ms:.3f}"]
                if start_wall is not None:
                    wt = _dt.datetime.fromtimestamp(start_wall + pt.t_ms / 1000.0)
                    row.append(wt.strftime("%H:%M:%S.") + f"{wt.microsecond // 1000:03d}")
                else:
                    row.append("")
                for v in variables:
                    val = pt.values.get(v.id, "")
                    row.append(str(val) if val is not None else "")
                lines.append(",".join(row))

        return {"success": True, "csv": "\n".join(lines), "count": len(lines) - 1}

    def read_record(self, uid: str, start_ms=None, end_ms=None, limit=None,
                    max_points: int | None = None) -> dict:
        """从落盘文件按时间范围读取样本（历史无上限，供前端全览/历史加载）

        max_points：全览降采样上限。当范围数据总点数超过该值时，按段均匀抽稀，
        保证覆盖全时长（每段取首尾点保真），避免超大 JSON 传输/前端内存爆炸。
        适合全览"看整体轮廓"；精细查看请缩小窗口或用 CSV 导出。

        返回 {success, segments: [{vars:[{id,name,type,address}], samples:[{t_ms, values}]}]}
        """
        rec = self._recorders.get(uid)
        if rec is None:
            return {"success": False, "error": "无落盘数据"}
        try:
            segments = rec.read_range(start_ms, end_ms, limit)
        except OSError as e:
            return {"success": False, "error": str(e)}
        if max_points and max_points > 0:
            segments = self._decimate_segments(segments, max_points)
        out = []
        for seg in segments:
            out.append({
                "vars": [
                    {"id": vid, "name": name, "type": typ, "address": addr}
                    for vid, name, typ, addr in seg["vars"]
                ],
                "samples": [{"t_ms": t, "values": vals} for t, vals in seg["samples"]],
            })
        return {"success": True, "segments": out}

    @staticmethod
    def _decimate_segments(segments: list, max_points: int) -> list:
        """按段均匀抽稀到约 max_points 点（每段按占比分配，保留首尾点）

        segments: [{vars, samples: [(t_ms, values), ...]}]
        """
        total = sum(len(s["samples"]) for s in segments)
        if total <= max_points:
            return segments
        out = []
        for seg in segments:
            samples = seg["samples"]
            n = len(samples)
            if n <= 1:
                out.append(seg)
                continue
            target = max(1, round(n * max_points / total))
            if n <= target:
                out.append(seg)
                continue
            step = n / target
            picked = [samples[min(int(i * step), n - 1)] for i in range(target)]
            # 保尾点：确保时间轴覆盖到数据末尾
            if picked[-1] != samples[-1]:
                picked.append(samples[-1])
            out.append({**seg, "samples": picked})
        return out

    # ── 工具 ──────────────────────────────────────────────

    def _var_to_dict(self, v: MonitoredVariable) -> dict:
        return {
            "id": v.id,
            "name": v.name,
            "address": v.address,
            "type": v.type,
            "size": v.size,
            "remark": v.remark,
            "refresh_sec": v.refresh_sec,
        }

    def check_elf_changed(self, uid: str) -> dict:
        """检测已加载的 ELF 文件是否在磁盘上发生变化（mtime 变化）。

        供前端轮询：采样未运行时定期调用，变化则提示用户是否重新加载。
        """
        import os
        path = self._elf_paths.get(uid)
        recorded = self._elf_mtimes.get(uid)
        if not path or recorded is None:
            return {"loaded": False, "changed": False}
        try:
            current = os.path.getmtime(path)
        except OSError:
            # 文件被删除或不可访问
            return {"loaded": True, "changed": False, "path": path, "error": "文件不可访问"}
        return {
            "loaded": True,
            "changed": current != recorded,
            "path": path,
            "mtime": current,
        }

    def get_status(self, uid: str) -> dict:
        return {
            "running": self.is_running(uid),
            "paused": self.is_paused(uid),
            "connected": backend.is_connected(uid),
            "transport": (self._transport.get(uid)
                          or self._last_transport.get(uid) or "swd"),
            "rtt_plus": self._public_rtt_plus_info(uid),
            "rate_hz": self._rate_hz.get(uid, 0),
            "actual_rate_hz": round(self._actual_rate_hz.get(uid, 0.0), 1),
            "variable_count": len(self._variables.get(uid, [])),
            "elf_loaded": uid in self._elf_decoders,
            "buffer_size": len(self._ring_buffers.get(uid, RingBuffer(1))),
            # 最新样本时间戳：CLI `monitor read --follow` 用它作为默认游标，
            # 避免把本次启动前的历史样本全部回放一遍。
            "latest_t_ms": self._latest_t_ms(uid),
        }

    def _latest_t_ms(self, uid: str):
        # 落盘器给了 None（还没落盘/落盘失败/文件被外部改动）时要继续回退到
        # RingBuffer，否则 latest_t_ms 会一直是 null——CLI `monitor read --follow`
        # 的默认游标就没有依据。
        rec = self._recorders.get(uid)
        if rec is not None:
            try:
                t = rec.latest_t_ms()
                if t is not None:
                    return t
            except Exception:
                pass
        rb = self._ring_buffers.get(uid)
        if rb is not None:
            try:
                samples = rb.get_all()
                return samples[-1].t_ms if samples else None
            except Exception:
                pass
        return None

    def on_probe_disconnected(self, uid: str):
        """探针断开时调用，清理 Monitor 会话"""
        # 只清理运行态；变量列表要留给重连后的下一次启动（见下方说明）
        if uid in self._running:
            self.stop(uid)
        # 清理 ELF 与 DWARF 缓存
        f = self._elf_files.pop(uid, None)
        if f:
            try:
                f.close()
            except Exception:
                pass
        self._elf_decoders.pop(uid, None)
        self._dwarf_info.pop(uid, None)
        self._dwarf_cache.pop(uid, None)
        # 释放落盘文件句柄（文件保留在磁盘上，历史/CSV 仍可读取）。不断连就一直
        # 占着句柄，探针拔掉后 backend 也不再驱动这个会话，属于纯泄漏。
        rec = self._recorders.get(uid)
        if rec is not None:
            try:
                rec.close()
            except Exception:
                pass
        # RTT 会话由 probe_registry.teardown → rtt_backend.cleanup_probe 统一停止，
        # 这里只清理归属标记（停止采样时线程已处理过自己启动的会话）。
        self._rtt_owned.pop(uid, None)
        self._transport.pop(uid, None)
        self._rtt_plus.pop(uid, None)
        self._transport_type.pop(uid, None)  # 探针断开后清除传输类型缓存，重连时重新检测
        self._pipeline_disabled.pop(uid, None)  # 同步清除流水线降级标志
        self._ring_buffers.pop(uid, None)
        # 变量列表保留：它只是 (名称/地址/类型) 元数据，重连后前端仍显示着同一批
        # 变量。这里清掉会导致"重连后点启动没有任何波形"（后端拿着空变量列表
        # 启动采样却不报错）。变量 id 也必须保持稳定，否则前端通道与波形对不上。

    def cleanup_all(self):
        """清理所有 Monitor 会话（应用退出时调用）"""
        for uid in list(self._running.keys()):
            self.stop(uid)
        for uid in list(self._elf_files.keys()):
            try:
                self._elf_files[uid].close()
            except Exception:
                pass
        self._elf_files.clear()
        self._elf_decoders.clear()
        self._dwarf_info.clear()
        self._dwarf_cache.clear()
        self._rtt_owned.clear()
        self._transport.clear()
        self._last_transport.clear()
        self._rtt_plus.clear()
        # 关闭并释放所有落盘器（会话文件保留在磁盘）
        for rec in self._recorders.values():
            try:
                rec.close()
            except Exception:
                pass
        self._recorders.clear()


# 全局单例
monitor_backend = MonitorBackend()
