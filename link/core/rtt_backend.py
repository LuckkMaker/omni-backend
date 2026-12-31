"""RTT (Real-Time Transfer) 后端

封装 pyOCD 的 RTTControlBlock，为每个已连接探针维护 RTT 会话。
后台轮询线程持续读取 up channel 数据，通过 WebSocket 推送到前端。
支持向 down channel 发送数据。

复用 pyOCD 的 RTT 实现（python/pyocd/debug/rtt.py），对标 J-Link RTT Viewer。
"""

import time
import base64
import re
import threading
import logging
from collections import deque
from typing import Optional

from core.pyocd_backend import backend
from core.events import event_manager

from core.probe_registry import probe_registry

def _log_rtt(level: str, message: str) -> None:
    event_manager.log(level, message.removeprefix("RTT: "), "rtt")

logger = logging.getLogger(__name__)

# 轮询间隔（秒）。10ms 平衡了实时性与 CPU 占用。
# pyOCD 的 rtt_cmd.py 用 1ms，但那是 CLI 单线程场景；
# 我们通过 WebSocket 推送，10ms 足够流畅且降低 CPU/USB 压力。
POLL_INTERVAL = 0.01

# RTT 操作锁（reset/start 共用）的等待与僵死判定参数。
# RTT_OP_LOCK_WAIT: 单次等待 per-uid 操作锁的秒数（不可太小，否则会过早报"上一个未完成"）。
# RTT_OP_LOCK_STALE_S: 上一操作持锁超过此时长，视为 to_thread 僵尸线程遗留
# （asyncio.wait_for 超时后线程无法取消、仍持锁），允许新请求强制重建锁并接管，
# 避免用户被永久卡在"已有另一个复位/启动正在进行中"。
RTT_OP_LOCK_WAIT = 6.0
RTT_OP_LOCK_STALE_S = 15.0

# ---- 控制块搜索参数 -------------------------------------------------------
# SEGGER RTT 控制块的 16 字节标识（不足 16 字节时 SEGGER 用 \0 补齐）。
# 必须按 16 字节完整比较：只比较 "SEGGER RTT" 这 10 字节会在控制块尚未初始化
# （全 0）或 RAM 中恰好存在同名常量时产生误判。
RTT_CB_ID = b'SEGGER RTT'
RTT_CB_ID_LEN = 16
# 4 字节粗扫魔数。用 'SEGG' 的整字（小端 0x47474553）做第一道过滤，
# 命中后再回读确认完整标识——把每个候选的读放大从 16 字节降到一次 16 字节读。
RTT_MAGIC = b'SEGG'
# 一次 read_memory_block32 读取的字数。实测 16KB/次在 CMSIS-DAP v2 下吞吐最佳，
# 再大（32KB）不会有额外收益（瓶颈在每字 0.13ms 的传输开销，而非 USB 往返）。
RTT_SCAN_WORDS_PER_READ = 4096
# 遇到坏块时二分下探的最小粒度（字）。到该粒度仍失败即判定为真实读失败，
# 避免把"某段 RAM 读不动"静默当成"没有控制块"。
RTT_SCAN_MIN_WORDS = 16
# 读取失败时的二分下探深度：16KB -> 4KB -> 1KB。再往下只是在确认"这段 RAM
# 读不动"这件事上反复发读请求——实测 J-Link 读不存在的 CCM 段时，16KB 大读会
# 先失败，随后 64KB 区段被放大成 2048 次读 + 1024 条 WARN，把一次扫描拖到几十秒
# （用户看到的 0x1000F2C0~0x1000F300 刷屏即此）。现在最多下探两级，1KB 仍失败
# 就整段跳过并只记一条结论。
RTT_SCAN_MAX_BISECT_DEPTH = 2
# 单个 region 记录的失败明细上限（错误信息只展示前几条，其余汇总成计数）。
RTT_SCAN_MAX_FAILURES = 8
# 扫描前对 region 起始做一次小读（16 字节）探测可读性：读不动就整段跳过，
# 不再用 16KB 大读去"发现"某段 RAM 不可读（J-Link 首次失败可能耗时数秒）。
RTT_SCAN_PROBE_BYTES = 16
# 连续多少个扫描块读取失败就判定整个 region 不可读并提前结束该 region。
RTT_SCAN_MAX_CONSECUTIVE_FAILURES = 2
# 启动前扫描控制块候选时最多返回多少个（boot+app 双固件通常 2 个）。
RTT_SCAN_MAX_CANDIDATES = 8
# 候选扫描的"低地址快速探测"范围（每个 RAM region 前 16KB）。
# 控制块几乎总在 .bss 前部，命中时无需再做 192KB 全扫（全扫约 6.5s）。
RTT_SCAN_QUICK_BYTES = 0x4000
# 通道名（SEGGER 的 acName 是 char[16]）的可信长度上限：pyOCD 读不到 '\0'
# 时会一路读到 512 字节，残留控制块的 sName 指向被擦除的 RAM 时就会得到
# 几百个 \xff 的"名字"。正常的通道名（含非 ASCII）不会有这么长。
RTT_CHANNEL_NAME_LIMIT = 128
# 通道名展示长度上限（J-Link RTT Viewer 同样只显示缩写）。
RTT_CHANNEL_NAME_MAX = 32

# pyOCD 用 errors='backslashreplace' 解码 sName 指向的 C 字符串，
# 非 UTF-8 字节会变成 "\xHH" 字面文本。
_CHANNEL_NAME_ESCAPE_RE = re.compile(r'\\x[0-9a-fA-F]{2}')

# ELF 中 RTT 控制块的符号名。pyOCD 官方 rtt_manager 也用这个名字。
# 固件加载 ELF 时优先用符号地址直接定位，可完全跳过 RAM 全扫描（192KB 全扫
# 在 CMSIS-DAP 下约 6.5s，是启动超时的主要来源）。
RTT_CB_SYMBOL = '_SEGGER_RTT'

# RTT 上行缓存上限（每探针）。pyOCD 的 RTTUpChannel.read() 是消费式读取：
# 读走的数据会同步写回目标 RdOff，之后再也读不到。GUI 只经 WebSocket 消费，
# 没有任何“回看”能力；CLI / 脚本 / CI 需要可重复读取，因此轮询线程必须把
# 读到的数据同时落一份有界缓存（对标 J-Link RTT Viewer 的终端滚动缓冲）。
RTT_CAPTURE_MAX_BYTES = 64 * 1024
# 单次 REST 读取允许的最大字节数（防止一次请求拷贝过大）
RTT_CAPTURE_MAX_READ = 1024 * 1024


def _channel_name(raw: Optional[str]) -> tuple[str, bool]:
    """清洗 pyOCD 解出的 RTT 通道名，返回 (可展示的名字, 是否可信)。

    控制块残留（描述符的 sName 指向被擦除/覆写的 RAM）时，pyOCD 读不到 '\\0'
    会把 512 字节垃圾解成 ``\\xff\\xff...`` 这样的长串。这类名字既不该展示，
    也说明该控制块没有被当前固件初始化——扫描候选时据此过滤残留块。
    """
    if not raw:
        return "", True
    trusted = len(raw) <= RTT_CHANNEL_NAME_LIMIT \
        and all(ch.isprintable() for ch in raw)
    if trusted:
        return raw[:RTT_CHANNEL_NAME_MAX], True
    # 垃圾名：保留第一个无效字节之前的部分（通常就是空串）
    cut = _CHANNEL_NAME_ESCAPE_RE.search(raw)
    head = raw[:cut.start()] if cut else raw
    head = "".join(ch for ch in head if ch.isprintable())
    return head[:RTT_CHANNEL_NAME_MAX], False


class RttCapture:
    """RTT 上行数据环形缓存（每个探针一个）。

    - 轮询线程按 ``append(channel, data)`` 追加，每个字节块分配一个单调 ``seq``；
      读端只需记住上次返回的 ``cursor`` 即可增量读取，无需服务端消费游标。
    - ``seq`` 在同一后端进程内跨 ``rtt start`` 单调递增（``start_seq`` 由
      RTTBackend 续用上一次的 ``next_seq``）；只有后端重启才从 1 开始。
    - 总字节数超过 ``max_bytes`` 时丢弃最旧的整块，并累计 ``dropped_bytes`` /
      ``dropped_chunks``；读端通过 ``lost`` 得知自己请求的 ``since`` 已被覆盖。
    - 单块大于总容量时只保留尾部（RTT up buffer 通常 ≤1 KB，这里仅防御异常配置）。

    线程安全：内部锁只保护 chunk 列表与计数；``read()`` 在锁内做浅拷贝后即释放，
    不会因大量读取阻塞轮询线程。
    """

    def __init__(self, max_bytes: int = RTT_CAPTURE_MAX_BYTES, start_seq: int = 1):
        self._max_bytes = max(64, int(max_bytes))
        self._chunks: deque = deque()
        self._bytes = 0
        # seq 在同一次后端进程内跨 RTT 会话单调递增：新 start 只清空缓冲，
        # 不重置编号，旧会话的 next_seq 仍可安全用作 --since 游标。
        self._next_seq = max(1, int(start_seq))
        self._dropped_bytes = 0
        self._dropped_chunks = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

    def append(self, channel: int, data: bytes) -> int:
        """追加一个通道读到的字节块，返回分配到的 seq（空数据返回 0）。"""
        if not data:
            return 0
        data = bytes(data)
        with self._lock:
            seq = self._next_seq
            self._next_seq += 1
            if len(data) > self._max_bytes:
                dropped = len(data) - self._max_bytes
                self._dropped_bytes += dropped
                data = data[-self._max_bytes:]
            while self._chunks and self._bytes + len(data) > self._max_bytes:
                old = self._chunks.popleft()
                self._bytes -= len(old["data"])
                self._dropped_bytes += len(old["data"])
                self._dropped_chunks += 1
            self._chunks.append({"seq": seq, "channel": int(channel), "data": data})
            self._bytes += len(data)
            self._cond.notify_all()
            return seq

    def wait_for_new(self, since: int, timeout: float) -> bool:
        """Wait until capture seq grows; lets Monitor avoid fixed polling."""
        with self._cond:
            if int(since) < self._next_seq:
                return True
            self._cond.wait(max(0.0, float(timeout)))
            return int(since) < self._next_seq

    def stats(self) -> dict:
        """缓存概览（供 /rtt/status 与 CLI 诊断）。"""
        with self._lock:
            oldest = self._chunks[0]["seq"] if self._chunks else self._next_seq
            return {
                "oldest_seq": oldest,
                "next_seq": self._next_seq,
                "buffered_bytes": self._bytes,
                "dropped_bytes": self._dropped_bytes,
                "dropped_chunks": self._dropped_chunks,
            }

    def read(
        self,
        since: int = 0,
        max_bytes: int = RTT_CAPTURE_MAX_BYTES,
        channel: Optional[int] = None,
    ) -> dict:
        """按 seq 增量读取。

        Args:
            since: 起始 seq（0 = 从当前最旧可用块开始）
            max_bytes: 单次返回的字节预算。按整块返回（不拆块），因此实际可能略超；
                只有在“已选到至少一块”之后才会因预算截断，绝不丢块内数据。
            channel: 仅返回该 up channel 的数据（None = 全部通道）

        Returns:
            {oldest_seq, next_seq, last_seq, cursor, truncated, lost, session_reset,
             dropped_bytes, dropped_chunks, chunks:[{seq, channel, size, data(base64)}]}

            session_reset: since 超出当前后端进程的序号（后端重启后 seq 从 1 开始），
                本次已从当前最旧数据重读。同一后端进程内 seq 跨 rtt start 单调递增。
        """
        limit = max(1, min(int(max_bytes), RTT_CAPTURE_MAX_READ))
        with self._lock:
            chunks = list(self._chunks)
            next_seq = self._next_seq
            dropped_bytes = self._dropped_bytes
            dropped_chunks = self._dropped_chunks

        oldest_seq = chunks[0]["seq"] if chunks else next_seq
        # since 大于 next_seq 只可能因为后端重启（seq 从 1 重新开始），或调用方
        # 使用了明显超前的游标。此时从当前最旧数据重读，并通过 session_reset 告知，
        # 而不是静默返回 0 字节。
        session_reset = bool(since and since > 0 and int(since) > next_seq)
        if session_reset:
            start = oldest_seq
            lost = False
        else:
            start = int(since) if since and since > 0 else oldest_seq
            lost = bool(since and since > 0 and start < oldest_seq)

        selected = []
        used = 0
        truncated = False
        for chunk in chunks:
            if chunk["seq"] < start:
                continue
            if channel is not None and chunk["channel"] != int(channel):
                continue
            size = len(chunk["data"])
            if selected and used + size > limit:
                truncated = True
                break
            selected.append(chunk)
            used += size

        last_seq = selected[-1]["seq"] if selected else max(start - 1, 0)
        # 预算截断时必须从下一块续读；否则说明已把截至 next_seq 的数据全部看过，
        # 直接推进到 next_seq（被 channel 过滤掉的块无需回看）。
        cursor = last_seq + 1 if truncated else next_seq
        return {
            "oldest_seq": oldest_seq,
            "next_seq": next_seq,
            "last_seq": last_seq,
            "cursor": cursor,
            "truncated": truncated,
            "lost": lost,
            "session_reset": session_reset,
            "dropped_bytes": dropped_bytes,
            "dropped_chunks": dropped_chunks,
            "chunks": [
                {
                    "seq": c["seq"],
                    "channel": c["channel"],
                    "size": len(c["data"]),
                    "data": base64.b64encode(c["data"]).decode("ascii"),
                }
                for c in selected
            ],
        }


def _halted_location(uid: str) -> str:
    """目标处于暂停态时，返回 "PC=0x... (symbol) LR=0x..." 形式的定位串。

    "找不到控制块" 最常见的根因是固件在初始化 RTT 之前就挂了（断言死循环、
    HardFault、PHY 初始化失败后 main 返回…）。只报 "未检测到控制块" 会把用户
    引向扫描逻辑；带上 PC/LR 与符号就能一眼看出真正原因。
    """
    try:
        session = backend._get_session(uid)
        if not session:
            return ""
        target = session.target
        pc = target.read_core_register('pc')
        try:
            lr = target.read_core_register('lr')
        except Exception:
            lr = None
    except Exception:
        return ""

    text = f"目标当前 PC=0x{pc:08X}"
    try:
        from core.elf_backend import elf_backend
        if elf_backend.is_loaded(uid):
            info = elf_backend.get_symbol_for_address(uid, pc)
            if info:
                name = info.get('name') if isinstance(info, dict) else str(info)
                if name:
                    text += f" ({name})"
            try:
                line = elf_backend.get_line_for_address(uid, pc)
                if line:
                    text += f" @ {line.get('file')}:{line.get('line')}"
            except Exception:
                pass
    except Exception:
        pass
    if lr is not None:
        text += f"，LR=0x{lr:08X}"
    return text


class _StartToken:
    """一次 RTT 启动流程的取消令牌。

    启动可能在 ``asyncio.wait_for`` 超时后仍留在后台线程里（to_thread 无法取消），
    也可能被用户 Stop 打断。令牌让仍在跑的启动流程在下一个检查点自行退出，
    而不是在 HTTP 已经返回失败后偷偷把会话装上去（表现为"前端显示超时，稍后日志
    却打印 RTT 启动成功"，随后 Stop/Start 状态完全错乱）。
    """

    __slots__ = ("cancel", "created_at")

    def __init__(self):
        self.cancel = threading.Event()
        self.created_at = time.monotonic()


class _RttSession:
    """一个 RTT 会话的完整状态（每个探针同时最多一个）。

    轮询线程持有会话对象本身，而不再每轮从共享字典按 uid 取状态：这样 stop()
    之后即使旧线程还卡在一次读里，它醒来也会发现"我已经不是当前会话"并退出，
    不会因为新会话复用了同一个 uid 而继续跑（旧实现会因此泄漏轮询线程，多个
    线程同时读同一 target，最终把 J-Link/应用拖死）。
    """

    __slots__ = ("uid", "cb", "lock", "running", "stop", "thread",
                 "up_channel", "down_channel", "expect_reset", "native_link",
                 "cb_address")

    def __init__(self, uid: str, cb, up_channel: int, down_channel: int):
        self.uid = uid
        self.cb = cb
        self.lock = threading.Lock()
        self.running = threading.Event()
        self.running.set()
        self.stop = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.up_channel = up_channel
        self.down_channel = down_channel
        # RTT 页面自己的 "Reset"（reset_target）会在复位后继续复用本会话；
        # 置位后轮询线程忽略这一次 S_RESET_ST，不把会话停掉。
        self.expect_reset = False
        # 控制块地址（由 _try_parse_at 记录）。用于轮询时校验控制块是否还在：
        # bootloader 直接跳 app（不复位）时没有复位事件，但 app 的 .bss 会覆盖
        # boot 的控制块，地址上的 "SEGGER RTT" 标识随之消失，据此判定固件已切换。
        self.cb_address = getattr(cb, '_omni_cb_address', None)
        # J-Link 原生 RTT 句柄（pyocd 逐次内存读在目标 WFI 时可能读回 0）。
        self.native_link = None


class RTTBackend:
    """RTT 后端

    为每个探针维护一个 RTTControlBlock 和轮询线程。
    线程安全：每个探针一把锁，协调 read（轮询线程）与 write（发送数据）。
    """

    def __init__(self):
        # uid -> _RttSession（当前活动会话）
        self._sessions: dict[str, _RttSession] = {}
        # uid -> _StartToken（正在进行的启动流程，可被 stop()/超时取消）
        self._starting: dict[str, _StartToken] = {}
        # 全局锁，保护字典操作
        self._global_lock = threading.Lock()
        # uid -> RTT 操作互斥锁（start/reset 共用，threading.Lock）。防止 asyncio.wait_for
        # 超时后残留的 to_thread 僵尸线程与下一次启动/复位请求并发操作同一 target
        # （重复复位/重复启轮询）。
        self._ops_locks: dict[str, threading.Lock] = {}
        # uid -> 最近一次成功获取操作锁的时间戳（monotonic），用于识别僵尸线程遗留
        # 长期持有操作锁的场景，从而允许 reset_target 强制接管。
        self._ops_lock_stamp: dict[str, float] = {}
        # uid -> 上行数据环形缓存（供 REST / CLI 增量读取；stop 后保留历史）
        self._captures: dict[str, RttCapture] = {}
        # uid -> 是否观测到目标复位（DHCSR.S_RESET_ST）。该位"读后即清"，任何
        # 读取 DHCSR 的代码都会把它消费掉；这里在每次读 DHCSR 时先把复位事件
        # 记下来，轮询线程再消费该标记，避免被状态查询接口抢先清掉而漏检。
        self._reset_events: dict[str, bool] = {}
        self._reset_events_lock = threading.Lock()
        # 订阅设备复位事件：经由 pyocd_backend / Zone / Flash 发起的复位会在
        # 复位完成后立刻广播，RTT 收到即作废当前会话，不再等轮询线程下一次
        # （最多 3s）去读 DHCSR 发现复位。
        event_manager.subscribe("device.reset", self._on_device_reset)

    def start(
        self,
        uid: str,
        address: Optional[int] = None,
        size: Optional[int] = None,
        up_channel: int = 0,
        down_channel: int = 0,
    ) -> dict:
        """启动 RTT（带每探针互斥 + 可取消令牌）

        此方法经 asyncio.to_thread 调用，外层有 RTT_START_TIMEOUT 兜底；但超时后
        线程并不会真正终止（to_thread 无法取消）。这里做两层保护：

        1. ``_starting`` 令牌：同一探针同时只允许一个启动流程，重复请求立即返回
           "启动仍在进行中"，不再排队 6s 后才失败；
        2. 令牌可被 :meth:`cancel_start` / :meth:`stop` 置位，后台线程在下一个
           检查点（每次块读、复位等待前后）自行退出，不会在 HTTP 已经超时之后
           再把会话装上去。
        """
        with self._global_lock:
            lock = self._ops_locks.setdefault(uid, threading.Lock())
            if uid in self._starting:
                return {"success": False, "busy": True,
                        "error": "该探针的 RTT 启动仍在进行中（正在扫描控制块），请稍候"}
        if not lock.acquire(timeout=RTT_OP_LOCK_WAIT):
            return {"success": False,
                    "error": "已有另一个 RTT 复位/启动操作进行中，请稍后重试"}
        token = None
        try:
            # 拿到操作锁后再次检查：避免与 stop() 或另一个刚结束的 start 竞争
            with self._global_lock:
                if uid in self._starting:
                    return {"success": False, "busy": True,
                            "error": "该探针的 RTT 启动仍在进行中（正在扫描控制块），请稍候"}
                token = _StartToken()
                self._starting[uid] = token
            return self._start_inner(uid, address=address, size=size,
                                     up_channel=up_channel,
                                     down_channel=down_channel, token=token)
        finally:
            if token is not None:
                with self._global_lock:
                    if self._starting.get(uid) is token:
                        self._starting.pop(uid, None)
            lock.release()

    def cancel_start(self, uid: str, reason: str = "timeout") -> bool:
        """请求取消该探针仍在进行的 RTT 启动（HTTP 超时 / stop / 断开时调用）。

        Returns:
            True 表示确实有一个启动流程被标记取消。
        """
        with self._global_lock:
            token = self._starting.get(uid)
        if token is None:
            return False
        token.cancel.set()
        _log_rtt("warning", f"RTT: 已请求取消正在进行的启动（{reason}）")
        return True

    def _start_inner(
        self,
        uid: str,
        address: Optional[int] = None,
        size: Optional[int] = None,
        up_channel: int = 0,
        down_channel: int = 0,
        token: Optional[_StartToken] = None,
    ) -> dict:
        """启动 RTT 核心实现（启动流程已在 start() 中加互斥）

        在目标 RAM 中搜索 RTT 控制块（SEGGER RTT 标识），解析 up/down 通道。
        搜索完成后恢复目标运行，使固件可以写入 RTT 缓冲区。

        Args:
            address: 控制块搜索起始地址，None 则自动扫描默认 RAM 区域
            size: 控制块搜索范围大小，None 则自动
            up_channel: 监听的 up channel 索引（target -> host）
            down_channel: 发送的 down channel 索引（host -> target）
            token: 启动取消令牌（None 表示独立调用，不响应取消）

        Returns:
            {success, up_channels, down_channels, error?}
        """
        if token is None:
            token = _StartToken()

        def _cancelled() -> bool:
            return token.cancel.is_set()

        def _cancelled_result() -> dict:
            return {"success": False, "cancelled": True,
                    "error": "RTT 启动已取消（超时/停止）"}

        # 已在运行则先返回当前状态
        with self._global_lock:
            current = self._sessions.get(uid)
            if current is not None and current.running.is_set():
                return self._build_start_result(current.cb, uid, up_channel, down_channel)

        if _cancelled():
            return _cancelled_result()

        # 互斥检查：Monitor 的 SWD 采样与 RTT 轮询会并发访问同一 target，必须互斥；
        # Monitor 的 RTT 模式本身依赖本会话取数（共用上行 capture 环），不能挡。
        try:
            from core.monitor_backend import monitor_backend
            if (monitor_backend.is_running(uid)
                    and monitor_backend.get_transport(uid) not in ("rtt", "rtt_plus")):
                return {"success": False,
                        "error": "Monitor 采样正在运行，请先停止 Monitor 再启动 RTT"}
        except Exception:
            pass

        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "Probe not connected"}

        target = session.target

        try:
            from pyocd.debug.rtt import RTTControlBlock
            from pyocd.core.memory_map import MemoryType
            from pyocd.core.target import Target

            # 对标 pyocd rtt CLI 的流程：
            # CLI 用 connect_mode='halt'（默认），连接时即 halt 目标，
            # 然后在 halt 状态下搜索控制块（RAM 内容保留），找到后再 resume。
            # 我们复用已有 session，目标可能正在运行，
            # 需要先 halt 再搜索，确保内存读取可靠。
            #
            # 关键修复：必须遍历所有 RAM region 搜索控制块。
            # STM32F407 等芯片有多个 RAM region（CCMRAM 0x10000000 + SRAM 0x20000000），
            # pyOCD 的 get_default_region_of_type(RAM) 只返回一个默认 region（可能是 CCMRAM），
            # 而 RTT 控制块通常在主 SRAM 中。J-Link RTT Viewer 也是扫描所有已知 RAM 区域。

            # 诊断：目标状态
            state = "unknown"
            # 必须在 halt 之前记录原始运行状态：搜索前会把目标 halt 住，
            # 之后再读 get_state() 永远是 HALTED，会把"运行中的固件找不到控制块"
            # 误判成"下载后停在复位向量"，从而触发【复位并运行】——在 boot/app
            # 双固件场景会把设备复位回另一个固件（副作用极大）。
            originally_halted = False
            originally_running = False
            try:
                state = target.get_state()
                originally_halted = (state == Target.State.HALTED)
                originally_running = (state == Target.State.RUNNING)
                _log_rtt("info", f"RTT: target state before search: {state}")
            except Exception:
                pass

            # 获取所有 RAM region（不能只搜索默认 RAM region）
            ram_regions = []
            try:
                mem_map = target.get_memory_map()
                ram_regions = list(mem_map.iter_matching_regions(type=MemoryType.RAM))
                # 扫描顺序：优先主 SRAM（0x2000_0000~0x3FFF_FFFF），再按容量从大到小。
                # 多数 Cortex-M 的控制块在 0x2000_0000 起的 .bss 里，而 CCM/DTCM
                # （如 STM32F407 的 0x1000_0000，64KB）通常没有 RTT 且可能根本读不动。
                # 先扫 SRAM 就能在 0.2s 内命中并完全跳过 CCM，避免开局先吃一次
                # 不可读区段的失败（J-Link 首次失败可达数秒）。
                ram_regions.sort(key=self._rtt_region_priority)
                if ram_regions:
                    _log_rtt("info", f"RTT: found {len(ram_regions)} RAM region(s):")
                    for i, r in enumerate(ram_regions):
                        _log_rtt("info", f"RTT:   [{i}] 0x{r.start:08X} "
                                          f"size=0x{r.length:X} ({r.length} bytes)"
                                          f"{f' (default)' if getattr(r, 'is_default', False) else ''}")
                else:
                    _log_rtt("warning", "RTT: no RAM region found in memory map")
            except Exception as e:
                _log_rtt("warning", f"RTT: failed to get RAM regions: {e}")

            # halt 目标，确保内存读取可靠（对标 CLI 的 connect_mode='halt'）
            try:
                target.halt()
                _log_rtt("info", "RTT: target halted for control block search")
            except Exception as e:
                _log_rtt("warning", f"RTT: halt failed (will try anyway): {e}")

            # 目标当前停在哪：这是"控制块不存在"时最有价值的信息。
            # 以前这里 dump 每个 RAM region 前 32 字节，但控制块几乎从不落在
            # region 起始处（本固件在 0x20000840，region 起始 0x20000000 完全是
            # 别的东西），所以那几行 hex 只会把人引向错误方向。
            _log_rtt("info", f"RTT: 目标状态 {state}，开始定位控制块")

            cb = None
            last_error = None
            # ELF 符号已经确认控制块地址上是未初始化数据（固件没跑到 SEGGER_RTT_Init）
            symbol_checked = False
            # 记录每个 region 的扫描结论，失败时汇总成可执行的错误信息
            scan_failures: list[str] = []
            # 本次启动中已确认不可读的地址范围。启动失败会复位重试搜索，
            # 不可读的 CCM 区段没必要每次再花几秒去失败一次（J-Link 首次
            # 访问坏区段可能要 2~9s）。
            dead_ranges: list[tuple[int, int]] = []
            # 本次搜索中跳过的残留控制块地址（通道名未初始化）。失败信息里要
            # 说清楚"看到的是旧块"，否则用户会以为扫描根本没找到东西。
            stale_blocks: list[int] = []

            def _in_dead_range(lo: int, hi: int) -> bool:
                for dead_lo, dead_hi in dead_ranges:
                    if lo < dead_hi and hi > dead_lo:
                        return True
                return False

            def _try_parse_at(addr: int, origin: str):
                """在指定地址解析控制块；不成立则返回 None。"""
                if _cancelled():
                    return None
                try:
                    cb_obj = RTTControlBlock.from_target(target, address=addr, size=0)
                    cb_obj.start()
                    if len(cb_obj.up_channels) > 0:
                        # 通道名是未初始化内存：该块没有被当前固件初始化（app/boot
                        # 切换后留下的残留块）。连上去只会"启动成功但没有数据"，
                        # 所以与扫描候选保持同一判定，直接忽略。
                        if RTTBackend._is_stale_block(cb_obj):
                            if addr not in stale_blocks:
                                stale_blocks.append(addr)
                            _log_rtt(
                                "warning",
                                f"RTT: 0x{addr:08X} 处控制块的通道名是未初始化数据"
                                f"（{origin}），判定为残留控制块，忽略")
                            return None
                        # 记下控制块地址：轮询线程据此判断控制块是否已被
                        # 新固件覆盖（boot 直接跳 app、不复位时没有 S_RESET_ST）。
                        cb_obj._omni_cb_address = addr
                        _log_rtt("info", f"RTT: 控制块已确认 @0x{addr:08X}（{origin}）")
                        return cb_obj
                    _log_rtt("warning", f"RTT: 0x{addr:08X} 处有 RTT 标识但无 up channel"
                                      f"（{origin}），忽略")
                except Exception as e:
                    _log_rtt("warning", f"RTT: 解析 0x{addr:08X} 失败（{origin}）: {e}")
                return None

            def _log_scan_result(r, res) -> None:
                """把一次 region 扫描的结论压缩成一两条日志（不再逐 64B 段刷屏）。"""
                failures = res.get("failures") or []
                if res.get("unreadable"):
                    _log_rtt(
                        "warning",
                        f"RTT: region 0x{r.start:08X} 不可读，已跳过"
                        + (f"（{failures[0]}）" if failures else ""))
                    return
                if failures:
                    shown = "；".join(failures[:2])
                    more = f" 等共 {res.get('failure_count', len(failures))} 段" \
                        if res.get("failure_count", len(failures)) > 2 else ""
                    _log_rtt(
                        "info",
                        f"RTT: region 0x{r.start:08X} 部分区段不可读（{shown}{more}），"
                        "已扫描可读部分")
                if res["hit"] is None:
                    _log_rtt("info", f"RTT: no control block in region 0x{r.start:08X}")

            def _search_control_block(limit_bytes: Optional[int] = None):
                """在所有 RAM region 中搜索 RTT 控制块

                如果用户指定了 address，只搜索指定范围；
                否则遍历所有 RAM region（对标 J-Link RTT Viewer 的行为）。
                limit_bytes 非 None 时，每个 RAM region 只扫描起始 limit_bytes
                字节（快速探测）；None 时完整扫描整个 region。
                每次块读之间都会检查取消令牌，Stop/HTTP 超时后能在一次读的
                时间内退出，而不是扫完整个 RAM。
                """
                nonlocal last_error
                del scan_failures[:]

                # 用户指定了地址，只搜索指定范围
                if address is not None:
                    range_end = address + (size or 1)
                    if _in_dead_range(address, range_end):
                        # 已经确认读不动：直接给出与首次失败一致的结论，不要用
                        # "跳过重复尝试"覆盖真正的错误（否则用户看不到根因）。
                        msg = f"0x{address:08X} 区段不可读（本次启动中已确认）"
                        scan_failures.append(msg)
                        if not last_error:
                            last_error = msg
                        _log_rtt("info",
                                          f"RTT: 用户指定范围 0x{address:08X} 在本次启动中"
                                          "已确认不可读，跳过重复尝试")
                        return None
                    _log_rtt("info", f"RTT: searching at specified address 0x{address:08X}"
                                      f"{f' size=0x{size:X}' if size else ''}...")
                    if size:
                        res = self._fast_scan_region(target, address, size,
                                                     cancel=token.cancel)
                        hit = res["hit"]
                        if res.get("unreadable"):
                            dead_ranges.append((address, range_end))
                        if res["candidates"]:
                            for cand in res["candidates"]:
                                cb_obj = _try_parse_at(cand, "用户指定范围内候选")
                                if cb_obj is not None:
                                    return cb_obj
                        if hit is None:
                            if res["failures"]:
                                scan_failures.extend(res["failures"])
                                last_error = (f"用户指定范围 0x{address:08X} "
                                              f"(size=0x{size:X}) 有区段无法读取："
                                              + "；".join(res["failures"][:2]))
                            elif not res["candidates"]:
                                last_error = (f"用户指定范围 0x{address:08X} "
                                              f"(size=0x{size:X}) 中未找到控制块")
                            return None
                    cb_obj = _try_parse_at(address, "用户指定地址")
                    if cb_obj is not None:
                        return cb_obj
                    if not last_error:
                        last_error = f"用户指定地址 0x{address:08X} 处没有可用的控制块"
                    return None

                # 自动模式：遍历所有 RAM region，用大块 read32 粗扫定位控制块
                for r in ram_regions:
                    if _cancelled():
                        return None
                    if _in_dead_range(r.start, r.start + r.length):
                        scan_failures.append(
                            f"0x{r.start:08X}~0x{r.start + r.length:08X} 不可读（已确认）")
                        _log_rtt("info",
                                          f"RTT: region 0x{r.start:08X} 本次启动中已确认"
                                          "不可读，跳过")
                        continue
                    effective = None
                    if limit_bytes is not None and r.length > limit_bytes:
                        effective = limit_bytes
                    scope = f"first {effective // 1024}KiB" if effective else "all"
                    _log_rtt("info", f"RTT: scanning RAM region 0x{r.start:08X} "
                                      f"(size=0x{r.length:X}, scope={scope})...")
                    res = self._fast_scan_region(target, r, max_bytes=effective,
                                                 cancel=token.cancel)
                    _log_scan_result(r, res)
                    if res.get("unreadable"):
                        dead_ranges.append((r.start, r.start + r.length))
                    for f in res["failures"]:
                        scan_failures.append(f)
                    if res["candidates"]:
                        for cand in res["candidates"]:
                            cb_obj = _try_parse_at(cand, f"region 0x{r.start:08X} 候选")
                            if cb_obj is not None:
                                return cb_obj
                if _cancelled():
                    return None
                if scan_failures:
                    last_error = ("控制块未找到，且以下 RAM 段无法读取：" +
                                  "；".join(scan_failures[:4]))
                else:
                    last_error = "Control block not found in any RAM region"
                return None

            # 第0优先：ELF 符号 _SEGGER_RTT。固件一般都把控制块放在 .bss 里，
            # 符号地址是确定值，一次读就能确认——完全不需要扫 RAM。
            # 这是把"192KB 全扫 6.5s"降成"1 次读 8ms"的关键优化。
            if address is None:
                sym_addr = None
                try:
                    from core.elf_backend import elf_backend
                    if elf_backend.is_loaded(uid):
                        sym_addr = elf_backend.get_symbol_address(uid, RTT_CB_SYMBOL)
                except Exception as e:
                    _log_rtt("info", f"RTT: 查询 {RTT_CB_SYMBOL} 符号失败: {e}")
                if sym_addr:
                    in_ram = any(r.start <= sym_addr < r.start + r.length for r in ram_regions)
                    if in_ram:
                        _log_rtt("info", f"RTT: ELF 符号 {RTT_CB_SYMBOL} = "
                                          f"0x{sym_addr:08X}，直接校验...")
                        try:
                            head = bytes(target.read_memory_block8(sym_addr, RTT_CB_ID_LEN))
                        except Exception as e:
                            head = b''
                            _log_rtt("warning",
                                              f"RTT: 读符号地址 0x{sym_addr:08X} 失败: {e}")
                        # 只比较 "SEGGER RTT" 这 10 字节：acID 是 16 字节数组，
                        # 后面的字节依 SEGGER 版本/编译期 SEGGER_RTT_SECTION 处理方式
                        # 可能是残留值（我们不比 16 字节，否则会漏掉真实控制块，
                        # 只是额外多走一遍扫描）。完整结构交给 pyOCD 解析器校验。
                        if head.startswith(RTT_CB_ID):
                            cb = _try_parse_at(sym_addr, f"{RTT_CB_SYMBOL} 符号")
                        elif head:
                            _log_rtt("info",
                                              f"RTT: 符号地址 0x{sym_addr:08X} 处不是已初始化的控制块"
                                              f"（当前 acID={head!r}）——固件可能还没跑到 "
                                              f"SEGGER_RTT_Init()")
                            symbol_checked = True
                    elif sym_addr:
                        _log_rtt("info", f"RTT: 符号 {RTT_CB_SYMBOL}=0x{sym_addr:08X} "
                                          f"不在任何 RAM region 内，跳过")

            # 第1轮：低地址快速探测（每个 RAM region 前 16KB）。控制块就在 .bss 前部
            # 时（绝大多数固件）这一步即可命中；16KB@28KB/s ≈ 0.6s，远快于原来的 64KB。
            if cb is None and not _cancelled():
                _log_rtt("info", "RTT: 低地址快速探测（每个 RAM region 前 16KB）...")
                cb = _search_control_block(limit_bytes=0x4000)

            if _cancelled():
                return _cancelled_result()

            # 只有"搜索前目标就已经暂停"才需要复位运行：主场景（如"下载程序后
            # 未复位运行"）固件尚未初始化 RTT，单纯 resume 不会重跑启动代码。
            # 这里必须使用搜索前记录的 originally_halted（搜索过程本身会 halt 目标）；
            # 且用户显式指定地址时绝不复位——该地址可能属于已切换的旧固件，
            # 复位只会把设备带回另一个固件，而且 RTT 客户端（如 SEGGER RTT Viewer）
            # 本就不应该为了附加会话而复位目标。
            target_halted = originally_halted
            # 已经通过 ELF 符号确认控制块地址上放着"未初始化的控制块"时，
            # 说明固件根本没跑到 SEGGER_RTT_Init()（或者压根没在跑）。
            # 此时反复复位运行只是在烧时间（实测每次复位+全扫约 8s，
            # 两轮就是 17s），改用一次完整扫描确认即可。
            if cb is None and address is None and target_halted and symbol_checked:
                _log_rtt("info",
                                  "RTT: 控制块地址上仍是未初始化数据，跳过复位重试，"
                                  "只做一次完整扫描确认...")
                cb = _search_control_block()
            elif cb is None and address is None and target_halted:
                _log_rtt("info",
                                  "RTT: 未找到控制块，执行【复位并运行】让固件初始化 RTT...")
                reset_attempts = 0
                max_reset_attempts = 2
                reboot_sleep = 1.2  # 等待固件启动并完成 RTT 控制块初始化
                while cb is None and reset_attempts < max_reset_attempts:
                    if _cancelled():
                        return _cancelled_result()
                    reset_attempts += 1
                    try:
                        target.reset(reset_type=None)   # 复位使固件从启动代码重新执行
                        target.resume()                 # 运行，让 RTT 初始化代码执行
                    except Exception as e:
                        _log_rtt("warning", f"RTT: 复位运行目标失败: {e}")
                        break

                    # 用 Event.wait 而不是 sleep：Stop/超时能在 1.2s 等待中立刻打断
                    if token.cancel.wait(reboot_sleep):
                        return _cancelled_result()

                    # 复位后目标可能停在 reset vector（reset catch），halt 确保内存读取可靠
                    try:
                        target.halt()
                    except Exception:
                        pass

                    _log_rtt("info",
                                      f"RTT: 复位运行后重试搜索控制块 "
                                      f"(attempt {reset_attempts}/{max_reset_attempts})...")
                    cb = _search_control_block()
                    if cb is not None:
                        last_error = None
                        break

                    if reset_attempts < max_reset_attempts:
                        _log_rtt("info",
                                          "RTT: 仍未找到控制块，再次复位运行尝试初始化...")

            # 目标正运行但低地址未命中：控制块可能位于 RAM 高地址，做一次完整扫描确认
            # （用户显式指定地址时只该看那个地址，重复"全扫"只是在同一个地址上重试）
            if cb is None and address is None and not target_halted and not _cancelled():
                _log_rtt("info", "RTT: 低地址未命中，对全部 RAM 完整扫描...")
                cb = _search_control_block()

            if _cancelled():
                return _cancelled_result()

            if cb is None or len(cb.up_channels) == 0:
                # 搜索过程 halt 了目标；若原本在运行必须恢复，避免附加失败后
                # 把用户固件停在调试器里（RTT 附加不应改变目标运行状态）。
                if originally_running:
                    try:
                        target.resume()
                    except Exception:
                        pass
                # 失败时给出可执行的诊断：
                #   1) 目标"当前停在哪"——固件在初始化 RTT 之前就挂住/跑飞时，
                #      控制块永远不存在，扫描再久也没用。带上 PC+符号一眼可见。
                #   2) 扫描过程中真实读不动的 RAM 段，而不是含糊的"未检测到控制块"。
                reason = f"（{last_error}）" if last_error else ""
                where = _halted_location(uid)
                msg = ("未检测到 SEGGER RTT 控制块" + reason + "。")
                if address is not None:
                    msg += ("若固件刚发生过切换（如 boot 跳到 app），该地址可能属于"
                            "旧固件，请重新扫描控制块后再启动。")
                if stale_blocks:
                    # 找到了标识但没有可用的通道名：这是旧固件留下的残块，
                    # 当前固件没有初始化 RTT。明确说出来，别让用户以为"没扫到"。
                    shown = "、".join(f"0x{a:08X}" for a in stale_blocks[:3])
                    msg += (f"RAM 中的 {len(stale_blocks)} 个残留控制块（{shown}）"
                            "通道名是未初始化数据，属于旧固件残留，不能用于当前固件；")
                if scan_failures:
                    # 扫描本身有读失败：真正的原因是"这些 RAM 段读不动"，
                    # 不要再让用户去怀疑固件有没有初始化 RTT。
                    msg += ("上述 RAM 段无法读取，通常说明目标内存映射与芯片不符"
                            "（例如把不存在的 CCM 区段列为 RAM）、目标掉电，"
                            "或调试探针访问受限；请确认目标型号/连接后重试。")
                elif where:
                    msg += f"{where}——"
                    msg += ("若该地址停在死循环/异常处理里，说明固件尚未执行到 "
                            "SEGGER_RTT_Init()，控制块还没被写进 RAM；"
                            "请先确认固件能正常启动。")
                else:
                    msg += ("请确认固件已链接并初始化 SEGGER RTT 库"
                            "（SEGGER_RTT_Init / SEGGER_RTT_ConfigUpBuffer），"
                            "或在启动参数中显式指定控制块地址。")
                _log_rtt("error", f"RTT: {msg}")
                return {"success": False, "error": msg}

            num_up = len(cb.up_channels)
            num_down = len(cb.down_channels)

            _log_rtt("info", f"RTT: control block found, {num_up} up channels, {num_down} down channels")

            # 验证 channel 索引有效性
            if up_channel >= num_up:
                up_channel = 0
            if down_channel >= num_down:
                down_channel = 0

            # 收尾竞态：控制块虽然找到了，但请求可能已经超时/被 Stop 取消。
            # 此时绝不能把会话装上去——否则前端已显示"启动失败/已停止"，后端却
            # 在轮询、稍后还推送 rtt.started（用户看到的"通知成功/状态错乱"）。
            with self._global_lock:
                if _cancelled() or self._starting.get(uid) is not token:
                    return _cancelled_result()
                previous = self._sessions.get(uid)
                session = _RttSession(uid, cb, up_channel, down_channel)
                self._sessions[uid] = session
                # 新会话从空缓存开始（固件重新初始化后控制块/缓冲区地址都可能变化），
                # 但 seq 续用上一次的 next_seq：这样旧会话的 --since 游标仍然有效，
                # 不会因为两个会话块数相同而误判成“没有新数据”。
                prev_capture = self._captures.get(uid)
                start_seq = prev_capture.stats()["next_seq"] if prev_capture is not None else 1
                self._captures[uid] = RttCapture(start_seq=start_seq)
                # 旧会话（理论上 stop() 已清理；这里兜底，避免线程泄漏）
                if previous is not None:
                    previous.stop.set()
                    previous.running.clear()

            # J-Link 原生 RTT 在目标暂停时绑定控制块，随后由 DLL 后台搬运数据；
            # 目标 WFI 时 pyocd 的逐次内存读读回全 0，原生 RTT 不受影响。
            session.native_link = self._start_native_rtt(
                uid, getattr(cb, "_omni_cb_address", None))

            # 找到控制块后恢复目标运行（对标 CLI：search → resume）
            try:
                target.resume()
            except Exception:
                pass
            # resume 后目标已不在用户暂停态，清掉历史 halt 归属，
            # 避免残留 owner 让新会话之后不敢自动恢复暂停目标。
            probe_registry.clear_halt(uid)

            # 清掉本次启动过程中（如控制块未找到时的复位重试）留下的
            # DHCSR.S_RESET_ST 与已记录的复位事件，避免轮询线程首次检查
            # 就把刚建立的会话当成"固件切换"停掉。
            self._read_dhcsr(uid, target)
            with self._reset_events_lock:
                self._reset_events.pop(uid, None)

            _log_rtt("info", f"RTT: started (up={up_channel}, down={down_channel})")
            event_manager.emit("rtt.started", {"uid": uid})

            # 启动轮询线程（线程持有 session 对象，stop 后不会被新会话"复活"）
            thread = threading.Thread(target=self._poll_loop, args=(session,),
                                      daemon=True, name=f"rtt-poll-{uid[:12]}")
            session.thread = thread
            thread.start()

            return self._build_start_result(cb, uid, up_channel, down_channel)

        except Exception as e:
            logger.exception("RTT start failed")
            _log_rtt("error", f"RTT: start failed: {e}")
            event_manager.emit("rtt.error", {"uid": uid, "error": str(e)})
            return {"success": False, "error": str(e)}

    @staticmethod
    def _native_jlink_link(uid: str):
        """返回该探针的 pylink.JLink（仅 J-Link），其他探针返回 None。"""
        try:
            py_session = backend._get_session(uid)
            probe = getattr(py_session, "probe", None)
            if probe is None:
                return None
            from pyocd.probe.jlink_probe import JLinkProbe
            if not isinstance(probe, JLinkProbe):
                return None
            return getattr(probe, "_link", None)
        except Exception:
            return None

    def _start_native_rtt(self, uid: str, cb_address: Optional[int]):
        """在目标暂停时启动 J-Link 原生 RTT；不可用时返回 None 走逐次内存读。"""
        link = self._native_jlink_link(uid)
        if link is None or not cb_address:
            return None
        try:
            try:
                link.rtt_stop()
            except Exception:
                pass
            link.rtt_start(cb_address)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    if int(link.rtt_get_num_up_buffers()) > 0:
                        return link
                except Exception:
                    pass
                time.sleep(0.05)
            try:
                link.rtt_stop()
            except Exception:
                pass
            _log_rtt("warning",
                     "J-Link 原生 RTT 启动超时，回退逐次内存读取")
        except Exception as e:
            try:
                link.rtt_stop()
            except Exception:
                pass
            _log_rtt("warning",
                     f"J-Link 原生 RTT 不可用，回退逐次内存读取: {e}")
        return None

    @staticmethod
    def _is_stale_block(cb) -> bool:
        """控制块是否是残留块（未被当前固件初始化）。

        判据：任一通道的名字解不出可读字符串。固件初始化 RTT 时一定会给通道
        写上名字（默认 "Terminal"）或留空（sName=0）；名字指向被擦除/覆写的
        RAM（pyOCD 解出几百个 ``\\xff``）只可能是 app/boot 切换留下的残块——
        连上去"启动成功"但永远没有数据。
        """
        for ch in (*cb.up_channels, *cb.down_channels):
            if not _channel_name(ch.name)[1]:
                return True
        return False

    @staticmethod
    def _channels_payload(cb) -> tuple[list, list]:
        """把控制块的 up/down 通道转成前端/CLI 使用的字典列表。

        pyOCD 解出的 name 可能是未初始化内存（几百个 ``\\xff``），这里统一
        清洗后再交给前端/CLI，避免垃圾串撑爆通道下拉框与控制块选择弹窗。
        """
        up_channels = [
            {"index": i, "name": _channel_name(ch.name)[0], "size": ch.size}
            for i, ch in enumerate(cb.up_channels)
        ]
        down_channels = [
            {"index": i, "name": _channel_name(ch.name)[0], "size": ch.size}
            for i, ch in enumerate(cb.down_channels)
        ]
        return up_channels, down_channels

    def scan_candidates(
        self,
        uid: str,
        address: Optional[int] = None,
        size: Optional[int] = None,
    ) -> dict:
        """扫描目标 RAM 中的所有 RTT 控制块候选，不启动会话。

        app 跳 boot 时 SRAM 不清零，旧 app 的控制块可能与 boot 新初始化的
        控制块同时留在 RAM 里。旧启动流程直接采用第一个命中（通常是低地址的
        旧块），导致 RTT 连上后没有任何数据。这里把所有能通过解析校验的候选
        都返回给前端，由用户选择；扫描只读内存，不建立会话、不做复位重试。

        性能：先扫每个 RAM region 的前 16KB（控制块几乎总在 .bss 前部，
        约 1s）；没有任何命中时才退化为全 RAM 扫描（约 6.5s）。

        返回 ``{"success": True, "candidates": [{address, up_channels,
        down_channels, matches_elf}]}``；扫描需要 halt 目标，结束时恢复原状态。
        """
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}
        target = session.target

        # 与 start/reset 共用 per-uid 操作锁，避免扫描期间另一个流程操作目标。
        with self._global_lock:
            op_lock = self._ops_locks.setdefault(uid, threading.Lock())
        if not op_lock.acquire(timeout=RTT_OP_LOCK_WAIT):
            return {"success": False,
                    "error": "已有另一个 RTT 启动/复位操作进行中，请稍后重试"}

        try:
            from pyocd.core.memory_map import MemoryType
            from pyocd.core.target import Target
            from pyocd.debug.rtt import RTTControlBlock

            # 读取内存需要可靠的 halt；记录原状态以便扫描后恢复运行。
            was_running = False
            try:
                was_running = target.get_state() == Target.State.RUNNING
            except Exception:
                pass
            try:
                target.halt()
            except Exception as e:
                _log_rtt("warning", f"RTT: 扫描控制块时 halt 失败: {e}")

            # 当前 ELF 的 _SEGGER_RTT 地址只作为提示/排序依据，不作为"正确固件"的判据。
            elf_cb_addr = None
            try:
                from core.elf_backend import elf_backend
                if elf_backend.is_loaded(uid):
                    elf_cb_addr = elf_backend.get_symbol_address(uid, RTT_CB_SYMBOL)
            except Exception:
                pass

            found: list[int] = []
            try:
                if address is not None:
                    ranges = [(address, size or 0x1000)]
                else:
                    mem_map = target.get_memory_map()
                    ram_regions = list(mem_map.iter_matching_regions(type=MemoryType.RAM))
                    ram_regions.sort(key=self._rtt_region_priority)
                    ranges = [(r.start, r.length) for r in ram_regions]

                def _collect(scope: Optional[int]):
                    for start, length in ranges:
                        if not length:
                            continue
                        res = self._fast_scan_region(
                            target, start,
                            max_bytes=(min(length, scope) if scope else length))
                        if res.get("unreadable"):
                            _log_rtt("info", f"RTT: 扫描 0x{start:08X} 不可读，跳过")
                        for cand in res["candidates"]:
                            if cand not in found:
                                found.append(cand)

                # 低地址快速探测：SEGGER 控制块几乎总在 .bss 前部（本对固件在
                # 0x20000020 / 0x20000320）。每个 RAM region 只扫前 16KB，
                # 0.6s 内即可列出常见场景的全部候选，避免每次启动全扫 192KB。
                _collect(RTT_SCAN_QUICK_BYTES)
                if not found and address is None:
                    # 低地址没命中时才做全 RAM 扫描（控制块被链接到高地址等少见情况）
                    _log_rtt("info", "RTT: 低地址未发现控制块，改为全 RAM 扫描...")
                    _collect(None)

                candidates = []
                for cand in found:
                    if len(candidates) >= RTT_SCAN_MAX_CANDIDATES:
                        break
                    try:
                        cb_obj = RTTControlBlock.from_target(target, address=cand, size=0)
                        cb_obj.start()
                    except Exception as e:
                        _log_rtt("info", f"RTT: 候选 0x{cand:08X} 解析失败: {e}")
                        continue
                    if len(cb_obj.up_channels) == 0:
                        continue
                    # 残留控制块（通道名指向未初始化内存）：列进选择弹窗只会让
                    # 用户选到"连上却没有数据"的旧块。
                    if self._is_stale_block(cb_obj):
                        _log_rtt(
                            "info",
                            f"RTT: 候选 0x{cand:08X} 的通道名是未初始化数据，"
                            "判定为残留控制块并跳过")
                        continue
                    up_channels, down_channels = self._channels_payload(cb_obj)
                    candidates.append({
                        "address": cand,
                        "up_channels": up_channels,
                        "down_channels": down_channels,
                        "matches_elf": elf_cb_addr == cand,
                    })

                # ELF 符号地址预选在前，其余按地址从高到低（新固件的控制块通常
                # 在更高的 .bss 地址，旧残留块留在低地址）。仅作默认排序提示。
                candidates.sort(key=lambda c: (0 if c["matches_elf"] else 1,
                                               -c["address"]))
                _log_rtt(
                    "info", f"RTT: 控制块扫描完成，发现 {len(candidates)} 个候选: "
                    + (", ".join(f"0x{c['address']:08X}" for c in candidates) or "无"))
                return {"success": True, "candidates": candidates}
            finally:
                if was_running:
                    try:
                        target.resume()
                    except Exception:
                        pass
        except Exception as e:
            logger.exception("RTT scan candidates failed")
            _log_rtt("error", f"RTT: 扫描控制块失败: {e}")
            return {"success": False, "error": str(e)}
        finally:
            op_lock.release()

    def _build_start_result(self, cb, uid: str, up_channel: int, down_channel: int) -> dict:
        """构建 start 成功返回结果

        ``address`` 是实际生效的控制块地址：前端/CLI 用它显示"连到了哪个块"。
        自动模式（扫描未命中后由 start 内部回退搜索命中）时调用方并不知道
        地址，必须以这里返回的为准，否则前端会拿到 null。
        """
        up_channels, down_channels = self._channels_payload(cb)
        return {
            "success": True,
            "address": getattr(cb, '_omni_cb_address', None),
            "up_channels": up_channels,
            "down_channels": down_channels,
            "up_channel": up_channel,
            "down_channel": down_channel,
        }

    @staticmethod
    def _rtt_region_priority(region) -> tuple:
        """RAM region 扫描顺序：主 SRAM 优先，其次容量大的。

        多数 Cortex-M 的 RTT 控制块在 0x2000_0000 起的 .bss 中；CCM/DTCM
        （如 STM32F407 的 0x1000_0000）通常没有 RTT，而且部分 J-Link 配置下
        根本读不动。先扫主 SRAM 可以在亚秒级命中并跳过这些区段。
        """
        start = getattr(region, "start", 0)
        length = getattr(region, "length", 0)
        preferred = 0 if 0x20000000 <= start < 0x40000000 else 1
        return (preferred, -int(length), int(start))

    def _poll_loop(self, session: _RttSession):
        """轮询线程：持续读取所有 up channel 数据并推送到前端

        线程持有创建它时的 ``session`` 对象：每轮先确认自己仍是该 uid 的当前
        会话（``self._sessions[uid] is session``），否则退出。这样 stop() 后
        即使线程还卡在一次读里，醒来也不会因为新会话复用了同一个 uid 而继续
        跑——旧实现会因此泄漏轮询线程，多线程同时读同一 target，最终拖死应用。

        自动恢复机制：定期检查目标内核状态，若检测到内核被暂停（如硬件复位后
        pyOCD 的 reset catch 机制暂停了内核），且非用户主动暂停，则自动 resume，
        使固件重新运行并恢复 RTT 数据流。同时重新读取控制块描述符，确保缓存
        的 buffer 地址/大小与复位后固件重新初始化的值一致。
        """
        uid = session.uid
        poll_interval = POLL_INTERVAL
        consecutive_errors = 0
        # 内核状态检查计数器（每 ~3 秒检查一次，避免高频 SWD 事务增加延迟）
        state_check_counter = 0
        STATE_CHECK_INTERVAL = 300  # 300 * 10ms = 3s

        while not session.stop.is_set():
            if self._sessions.get(uid) is not session:
                break

            # 探针已断开（只由仍持有会话的一方通知，避免 stop() 已通知后重复）
            if not backend.is_connected(uid):
                event_manager.emit("rtt.stopped", {"uid": uid, "reason": "disconnected"})
                break

            # 定期检查目标状态，处理复位/暂停/无复位固件切换（boot 直接跳 app）
            state_check_counter += 1
            if state_check_counter >= STATE_CHECK_INTERVAL:
                state_check_counter = 0
                self._check_and_handle_target_change(session)
                # 检测到固件变化时会停止会话（见 _check_and_handle_target_change），
                # 立即退出，不要再用旧控制块读一轮。
                if session.stop.is_set() or self._sessions.get(uid) is not session:
                    break

            # 与调试/Flash 操作协调：commander 调试命令、寄存器读取、Flash 操作
            # 都会持有 per-uid op_lock。RTT 轮询用非阻塞方式获取，拿不到就跳过本轮，
            # 避免两者并发访问同一 target（pyOCD target 不是线程安全的），
            # 典型症状是偶发的 "Target is not halted" 或寄存器读取失败。
            op_lock = backend.get_op_lock(uid)
            if not op_lock.acquire(blocking=False):
                session.stop.wait(poll_interval)
                continue

            sleep_for = poll_interval
            try:
                capture = self._captures.get(uid)
                with session.lock:
                    # 遍历所有 up channels，分别读取并推送
                    for up_idx, up_ch in enumerate(session.cb.up_channels):
                        try:
                            if session.native_link is not None:
                                limit = max(1, min(int(getattr(up_ch, "size", 0) or 4096), 4096))
                                data = session.native_link.rtt_read(up_idx, limit)
                                data = bytes(data) if data else None
                            else:
                                data = up_ch.read()
                        except Exception:
                            # 单个通道读取失败不影响其他通道
                            data = None
                        if data:
                            # 先落缓存，再推 WebSocket：GUI 与 CLI/CI 看到的是同一份数据，
                            # 且 REST 侧不会因为 GUI 未连接而拿不到任何日志。
                            if capture is not None:
                                try:
                                    capture.append(up_idx, data)
                                except Exception:
                                    pass
                            event_manager.emit("rtt.data", {
                                "uid": uid,
                                "channel": up_idx,
                                "data": base64.b64encode(data).decode("ascii"),
                                "size": len(data),
                            })
                consecutive_errors = 0
            except Exception as e:
                consecutive_errors += 1
                if consecutive_errors <= 3:
                    logger.warning(f"RTT poll error (#{consecutive_errors}): {e}")
                if consecutive_errors == 1:
                    event_manager.emit("rtt.error", {"uid": uid, "error": str(e)})
                # 错误时退避，避免刷屏
                sleep_for = min(0.5, poll_interval * (2 ** consecutive_errors))
            finally:
                op_lock.release()
            session.stop.wait(sleep_for)

        # 线程退出时清理
        _log_rtt("info", f"RTT: polling stopped for probe {uid[:16]}")

    def _read_dhcsr(self, uid: str, target) -> Optional[int]:
        """读取 Cortex-M DHCSR，并记录 S_RESET_ST 复位事件。

        读取会清除 sticky 的 ``S_RESET_ST``（"自上次读 DHCSR 后是否复位过"），
        单次读即可同时拿到"是否刚复位"和"是否暂停"——普通 ``NVIC_SystemReset``
        （app 跳 boot）不会让内核处于 HALTED，只靠 get_state() 检测不到。

        由于该位"读后即清"，状态查询接口（/rtt/device/state 等）也会消费它；
        所以这里把复位事件记到 ``_reset_events[uid]``，由轮询线程统一消费，
        避免被别的调用抢先读掉导致漏检。
        """
        try:
            from pyocd.coresight.cortex_m import CortexM
            core = getattr(target, 'selected_core', None) or target
            dhcsr = int(core.read32(CortexM.DHCSR))
        except Exception:
            return None
        if dhcsr & CortexM.S_RESET_ST:
            with self._reset_events_lock:
                self._reset_events[uid] = True
        return dhcsr

    @staticmethod
    def _control_block_invalid(session: _RttSession, target) -> bool:
        """会话控制块地址上的 "SEGGER RTT" 标识是否已消失。

        用于检测**没有复位事件**的固件切换：bootloader 通过 iap_app_jump()
        直接设置 MSP/VTOR 后跳转，内核既不复位也不暂停，DHCSR 没有任何信号；
        但 app 的 .bss 会覆盖 bootloader 的控制块，原地址上的标识随之消失，
        说明当前会话已失效。读失败时返回 False，交给其他检测，避免偶发
        链路错误误停会话。
        """
        addr = session.cb_address
        if not addr:
            return False
        # J-Link 原生 RTT 会话仍用 pyocd 读内存会读回 0（目标 WFI 时），
        # 不能据此判定控制块被覆盖；复位/暂停由 DHCSR 检测。
        if getattr(session, "native_link", None) is not None:
            return False
        try:
            head = bytes(target.read_memory_block8(addr, RTT_CB_ID_LEN))
        except Exception:
            return False
        return not head.startswith(RTT_CB_ID)

    def _check_and_handle_target_change(self, session: _RttSession):
        """检查目标是否复位/暂停/切换固件，是则恢复运行并停止当前会话。

        固件切换后原控制块地址属于旧固件，继续轮询只会读到过期缓冲、表现为
        "连接着却一直没有输出"。三条判据覆盖不同切换方式：

        1. DHCSR.S_RESET_ST：硬件复位 / 固件自复位（按键+复位、NVIC_SystemReset）；
        2. DHCSR.S_HALT/S_LOCKUP：reset catch 暂停等；
        3. 控制块地址上的 "SEGGER RTT" 标识消失：boot 直接跳 app（不复位、
           不暂停）时，app 的 .bss 覆盖 boot 的控制块。

        命中后停止会话并以 ``reason="reset"`` 通知前端：清空记住的控制块地址，
        下次启动重新扫描并让用户选择。

        注意：本方法在轮询线程内执行，stop() 不会 join 自身线程，安全。
        """
        uid = session.uid
        if probe_registry.halted_by(uid):
            return  # 目标由 Zone/Monitor/RTT 用户主动暂停，不自动恢复
        if session.stop.is_set() or self._sessions.get(uid) is not session:
            return

        # 与调试/Flash 操作互斥：拿不到就跳过本轮状态检查，避免并发访问 target。
        op_lock = backend.get_op_lock(uid)
        if not op_lock.acquire(blocking=False):
            return
        try:
            from pyocd.coresight.cortex_m import CortexM
            target = getattr(session.cb, 'target', None)
            if target is None:
                py_session = backend._get_session(uid)
                if not py_session:
                    return
                target = py_session.target

            dhcsr = self._read_dhcsr(uid, target)
            with self._reset_events_lock:
                reset_seen = self._reset_events.pop(uid, False)
            if dhcsr is not None:
                halted = bool(dhcsr & (CortexM.S_HALT | CortexM.S_LOCKUP))
            else:
                # 读不到 DHCSR（非 Cortex-M 或链路异常）时退回状态查询
                from pyocd.core.target import Target
                try:
                    halted = target.get_state() == Target.State.HALTED
                except Exception:
                    halted = False

            stale = self._control_block_invalid(session, target)

            if not (reset_seen or halted or stale):
                return

            # RTT 页面自己的 Reset 按钮：复位后续用同一固件/控制块，不停止会话
            with self._global_lock:
                expected = session.expect_reset
                session.expect_reset = False
            if expected:
                if halted:
                    try:
                        target.resume()
                    except Exception:
                        pass
                return

            if reset_seen:
                reason = "目标复位（S_RESET_ST）"
            elif halted:
                reason = "目标内核暂停（S_HALT）"
            else:
                reason = "控制块已被覆盖，固件已切换（无复位跳转）"
            _log_rtt(
                "info",
                f"RTT: 检测到{reason}，恢复运行并停止当前 RTT 会话，"
                "等待重新扫描控制块...")
            if halted:
                try:
                    target.resume()
                except Exception as e:
                    _log_rtt("warning", f"RTT: 自动 resume 失败: {e}")
            # 原控制块地址可能已属于旧固件，停止会话让前端重新扫描选择。
            self.stop(uid, reason="reset")
        except Exception:
            pass  # 状态检查失败不影响正常轮询
        finally:
            op_lock.release()

    # ── 目标设备控制（Run/Halt/Reset）─────────────────────────
    # 直接操作 session.target，不影响轮询线程。
    # Run/Halt/Reset 是毫秒级操作，轮询线程的读取有错误恢复机制，
    # 短暂冲突由 consecutive_errors 退避处理。

    def run_target(self, uid: str) -> dict:
        """运行目标内核（resume）

        清除暂停归属，允许轮询线程的自动恢复机制正常工作。
        """
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}
        try:
            session.target.resume()
            probe_registry.clear_halt(uid)
            _log_rtt("info", "RTT: 目标内核已运行 (run)")
            return {"success": True, "state": "running"}
        except Exception as e:
            _log_rtt("warning", f"RTT: run 目标失败: {e}")
            return {"success": False, "error": str(e)}

    def halt_target(self, uid: str) -> dict:
        """暂停目标内核（halt）

        登记 RTT 暂停归属，防止轮询线程自动恢复内核。
        """
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}
        try:
            session.target.halt()
            probe_registry.acquire_halt(uid, "rtt")
            _log_rtt("info", "RTT: 目标内核已暂停 (halt)")
            return {"success": True, "state": "halted"}
        except Exception as e:
            _log_rtt("warning", f"RTT: halt 目标失败: {e}")
            return {"success": False, "error": str(e)}

    def reset_target(self, uid: str, run: bool = True) -> dict:
        """仅复位目标芯片

        只执行芯片硬件复位；run=True 时复位后顺带 resume 让固件继续运行，
        不做 RTT 控制块重搜/重初始化（固件重跑的 RTT 控制块通常在同一地址，
        签名与指针会在下次读取时由固件重新写入）。

        Args:
            run: True=复位后运行（重启固件），False=复位后保持 halt
        """
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接"}

        # 与 start() 共用同一把 per-uid 操作锁，串行化同一探针的复位/启动流程，
        # 避免并发复位/启动重复复位目标、重复启轮询。
        # 注意：操作锁必须用独立变量 op_lock 保存，绝不能在 try 块内被其他用途
        # 的同名局部变量覆盖，否则 finally 里的 op_lock.release() 会释放一把
        # 本线程从未获取的锁，抛 RuntimeError: release unlocked lock。
        acquired = False
        with self._global_lock:
            op_lock = self._ops_locks.setdefault(uid, threading.Lock())
        if op_lock.acquire(timeout=RTT_OP_LOCK_WAIT):
            acquired = True
        else:
            # 拿不到锁：可能是上一复位/启动仍在进行，也可能是 wait_for 超时后遗留的
            # to_thread 僵尸线程仍长期持锁（J-Link 下 SWD 偶发挂起常见）。
            with self._global_lock:
                held_for = time.monotonic() - self._ops_lock_stamp.get(uid, 0.0)
                is_stale = held_for > RTT_OP_LOCK_STALE_S
            if not is_stale:
                # 上一个操作仍在正常进行（持锁未超时），让其自然完成，不强行干预
                return {"success": False,
                        "error": "上一次复位/启动尚未完成，请稍后再试"}
            # 僵尸线程遗留的僵死锁：强制重建锁并接管，避免用户被永久卡住
            _log_rtt("warning",
                              f"RTT: 检测到僵尸操作锁（已持 {held_for:.1f}s），强制接管重试复位")
            with self._global_lock:
                self._ops_locks.pop(uid, None)
                op_lock = threading.Lock()
                self._ops_locks[uid] = op_lock
            if not op_lock.acquire(timeout=RTT_OP_LOCK_WAIT):
                return {"success": False,
                        "error": "上一次复位/启动尚未完成，请稍后再试"}
            acquired = True
        # 记录本次获取锁的时间戳，供后续请求判断是否僵死
        with self._global_lock:
            self._ops_lock_stamp[uid] = time.monotonic()
            # 这是 RTT 页面自己的复位：轮询线程不应把随后的 S_RESET_ST 当成
            # "固件切换"而停掉会话（固件没变，控制块地址仍有效）。
            rtt_session = self._sessions.get(uid)
            if rtt_session is not None:
                rtt_session.expect_reset = True
        try:
            # 复位分步日志：J-Link 下复位可能在某一步永久挂起（疑似 SWD 或 J-Link 驱动阻塞），
            # 卡住时日志会停在对应 [n/3] 以定位挂起点。
            _log_rtt("info", "RTT: reset[1/3] halt...")
            # 1) halt 目标（确保安全操作）
            try:
                session.target.halt()
            except Exception:
                pass

            _log_rtt("info", "RTT: reset[2/3] core reset...")
            # 2) 复位目标芯片；--no-run 用 reset_and_halt，避免 reset 后自动运行
            if run:
                session.target.reset(reset_type=None)
            else:
                session.target.reset_and_halt()
            _log_rtt("info", f"RTT: 目标已复位 (run={run})")

            _log_rtt("info", "RTT: reset[3/3] resume...")
            if run:
                # 3) resume 目标，让固件继续运行（重启固件），不重搜/重初始化 RTT 控制块
                try:
                    session.target.resume()
                except Exception:
                    pass
                probe_registry.clear_halt(uid)
            else:
                probe_registry.acquire_halt(uid, "rtt")

            # 注意：这里不主动读 DHCSR 清 S_RESET_ST。轮询线程下一次检查读到
            # 该标志时会消费 expect_reset 并跳过停止会话（读 DHCSR 本身即清标志），
            # 从而不会把下一次真实复位也吞掉。
            state = "running" if run else "halted"
            _log_rtt("info", "RTT: reset 完成，仅芯片复位")
            return {"success": True, "state": state}
        except Exception as e:
            # 复位失败时撤销标记，避免下一次真实复位被吞掉
            with self._global_lock:
                rtt_session = self._sessions.get(uid)
                if rtt_session is not None:
                    rtt_session.expect_reset = False
            _log_rtt("warning", f"RTT: reset 目标失败: {e}")
            return {"success": False, "error": str(e)}
        finally:
            # 只释放本线程实际获取到的操作锁；绝不释放被内层逻辑覆盖/从未持有的锁
            if acquired:
                op_lock.release()

    def _read_region_block32(self, target, addr: int, words: int, failures: list,
                             depth: int = 0,
                             counter: Optional[dict] = None) -> list:
        """读取 words 个字；遇到坏块时**有限深度**二分下探定位读不动的段。

        返回实际读到的 (起始地址, 字列表) 列表——可能是 0/1/多段。

        旧实现一路二分到 64 字节：一个 64KB 的不可读区段会被放大成 2048 次读 +
        1024 条失败记录（用户看到的 0x1000F2C0~0x1000F300 刷屏），J-Link 下首次
        16KB 读就可能阻塞数秒，最终把 RTT 启动拖过超时。现在最多下探
        ``RTT_SCAN_MAX_BISECT_DEPTH`` 级（16KB→4KB→1KB），1KB 仍失败就整段记为
        不可读；失败明细还有条数上限，避免日志/内存被刷爆。

        counter 可选：累计真实失败段数（含超出明细上限的部分），调用方据此判断
        「整段不可读」。
        """
        try:
            return [(addr, target.read_memory_block32(addr, words))]
        except Exception as e:
            remaining = RTT_SCAN_MAX_FAILURES - len(failures)
            if counter is not None:
                counter["n"] = counter.get("n", 0) + 1
            if (words <= RTT_SCAN_MIN_WORDS
                    or depth >= RTT_SCAN_MAX_BISECT_DEPTH
                    or remaining <= 0):
                if remaining > 0:
                    failures.append(
                        f"0x{addr:08X}~0x{addr + words * 4:08X} 读取失败（{e}）")
                return []
            # 四等分（比二分少一层、且同一层失败可被调用方判定为整段不可读）
            part = words // 4
            if part < RTT_SCAN_MIN_WORDS:
                part = words // 2
                splits = 2
            else:
                splits = 4
            out: list = []
            for i in range(splits):
                sub_addr = addr + i * part * 4
                sub_words = part if i < splits - 1 else words - part * (splits - 1)
                if sub_words <= 0:
                    break
                out += self._read_region_block32(target, sub_addr, sub_words,
                                                 failures, depth + 1, counter)
            return out

    def _fast_scan_region(self, target, region, max_bytes: Optional[int] = None,
                          magic: bytes = RTT_MAGIC,
                          control_block_id: bytes = RTT_CB_ID,
                          cancel: Optional[threading.Event] = None) -> dict:
        """在单个 RAM region（或任意地址区间）中快速定位 RTT 控制块。

        用大块 read_memory_block32 批量读取，在 host 侧匹配 'SEGG' 前缀
        （小端 word）。命中后再按字内偏移还原真实起始地址并回读 16 字节确认
        完整 'SEGGER RTT' 标识——所以控制块即使不是 4 字节对齐也能找到。

        返回 {"hit", "candidates", "failures", "unreadable", "failure_count",
        "reads"}：
          hit           第一个确认命中的控制块地址（兼容旧调用方）
          candidates    在范围内确认带完整标识的候选地址列表
          failures      读取失败的 RAM 段描述（有上限，调用方必须报出来）
          unreadable    起始探测即失败 / 连续失败：整段不可读，已提前放弃
          failure_count 实际失败段总数（可能大于 len(failures)）
          reads         实际发出的读请求次数（测试与诊断用）

        max_bytes 非 None 时只扫描 region 起始 max_bytes（0 或 None 表示全扫）。
        region 也可以是整数起始地址（此时 max_bytes 必须给出长度）。
        cancel 置位时在块边界立即返回。
        """
        magic_int = int.from_bytes(magic, 'little')  # b'SEGG' -> 0x47474553
        if isinstance(region, int):
            start = region
            if max_bytes is None:
                raise ValueError("region 为整数地址时必须给出 max_bytes 作为长度")
            span = max_bytes
        else:
            start = region.start
            span = region.length if (max_bytes is None or max_bytes <= 0) \
                else min(max_bytes, region.length)
        region_end = start + span
        cid_len = max(RTT_CB_ID_LEN, len(control_block_id))
        failures: list = []
        candidates: list = []
        fail_counter = {"n": 0}
        reads = 0
        hit = None
        unreadable = False

        def _note_failure(text: str) -> None:
            fail_counter["n"] += 1
            if len(failures) < RTT_SCAN_MAX_FAILURES:
                failures.append(text)

        # 起始可读性探测：16 字节，读不动就整段跳过。比"读 16KB 才发现读不动"
        # 少一次可能长达数秒的 J-Link 失败重试，也不会产生大量失败明细。
        if span > 0:
            probe_len = min(RTT_SCAN_PROBE_BYTES, span)
            reads += 1
            try:
                probe = bytes(target.read_memory_block8(start, probe_len))
            except Exception:
                probe = None
                unreadable = True
            if probe is None:
                _note_failure(f"0x{start:08X} 起始 {probe_len} 字节不可读")
                return {"hit": None, "candidates": [], "failures": failures,
                        "unreadable": True, "failure_count": fail_counter["n"],
                        "reads": reads}

        consecutive_failures = 0
        addr = start
        while addr < region_end:
            if cancel is not None and cancel.is_set():
                break
            n = min(RTT_SCAN_WORDS_PER_READ, (region_end - addr) // 4)
            if n <= 0:
                break
            before = fail_counter["n"]
            reads += 1
            for base, words in self._read_region_block32(target, addr, n, failures,
                                                         0, fail_counter):
                for i, w in enumerate(words):
                    w &= 0xFFFFFFFF
                    # 4 字节对齐命中；同时检查跨字的不对齐命中（'SEGG' 落在
                    # 字内偏移 1~3 时会跨到下一个字）。旧实现对每个偏移都回读
                    # 16 字节确认，非对齐偏移永远不可能命中，纯属浪费读请求。
                    offsets = [0] if w == magic_int else []
                    if i + 1 < len(words):
                        nxt = words[i + 1] & 0xFFFFFFFF
                        for off in (1, 2, 3):
                            shifted = ((w >> (8 * off)) |
                                       ((nxt << (32 - 8 * off)) & 0xFFFFFFFF))
                            if shifted == magic_int:
                                offsets.append(off)
                    for off in offsets:
                        cand = base + i * 4 + off
                        if cand < start or cand + cid_len > region_end:
                            continue
                        if cand in candidates:
                            continue
                        reads += 1
                        try:
                            raw = bytes(target.read_memory_block8(cand, cid_len))
                        except Exception as e:
                            _note_failure(f"0x{cand:08X} 候选确认读取失败（{e}）")
                            continue
                        if raw.startswith(control_block_id):
                            candidates.append(cand)
                            if hit is None:
                                hit = cand
            if fail_counter["n"] > before:
                consecutive_failures += 1
                if consecutive_failures >= RTT_SCAN_MAX_CONSECUTIVE_FAILURES:
                    # 连续两个 16KB 块读不动：这不是"局部坏点"，而是整段不可读
                    # （CCM/未上电的 RAM 区…），继续扫只会重复失败。
                    unreadable = True
                    break
            else:
                consecutive_failures = 0
            addr += n * 4
        return {"hit": hit, "candidates": candidates, "failures": failures,
                "unreadable": unreadable, "failure_count": fail_counter["n"],
                "reads": reads}

    def get_core_state(self, uid: str) -> dict:
        """查询目标内核状态"""
        session = backend._get_session(uid)
        if not session:
            return {"success": False, "error": "探针未连接", "state": "unknown"}
        try:
            from pyocd.core.target import Target
            # 先读一次 DHCSR 记录可能存在的复位事件（S_RESET_ST 读后即清），
            # 否则本接口会与轮询线程抢着消费该位，导致固件切换漏检。
            self._read_dhcsr(uid, session.target)
            state = session.target.get_state()
            if state == Target.State.RUNNING:
                return {"success": True, "state": "running"}
            elif state == Target.State.HALTED:
                return {"success": True, "state": "halted"}
            else:
                return {"success": True, "state": str(state).lower()}
        except Exception as e:
            return {"success": False, "error": str(e), "state": "unknown"}

    def send(self, uid: str, data: bytes, channel: Optional[int] = None) -> dict:
        """向 down channel 发送数据

        Args:
            data: 原始字节数据
            channel: down channel 索引，None 则使用启动时选中的
        """
        with self._global_lock:
            session = self._sessions.get(uid)
        if session is None:
            return {"success": False, "error": "RTT not started"}

        down_idx = channel if channel is not None else session.down_channel

        try:
            with session.lock:
                if down_idx >= len(session.cb.down_channels):
                    return {"success": False, "error": f"Invalid down channel {down_idx}"}
                if not session.cb.down_channels:
                    return {"success": False, "error": "No down channels available"}
                written = session.cb.down_channels[down_idx].write(data)
                return {"success": True, "bytes_written": written}
        except Exception as e:
            logger.exception("RTT send failed")
            return {"success": False, "error": str(e)}

    def send_text(self, uid: str, text: str, channel: Optional[int] = None, append_newline: bool = False) -> dict:
        """发送文本数据（UTF-8 编码）"""
        if append_newline:
            text += "\n"
        data = text.encode("utf-8")
        return self.send(uid, data, channel)

    def get_channels(self, uid: str) -> dict:
        """获取当前 RTT 通道信息"""
        with self._global_lock:
            session = self._sessions.get(uid)
        if session is None:
            return {"success": False, "error": "RTT not started"}
        return self._build_start_result(session.cb, uid,
                                        session.up_channel, session.down_channel)

    def get_capture_stats(self, uid: str) -> dict:
        """上行缓存统计；该探针从未启动过 RTT 时返回 available=False。"""
        capture = self._captures.get(uid)
        if capture is None:
            return {"available": False, "buffered_bytes": 0, "next_seq": 0, "oldest_seq": 0,
                    "dropped_bytes": 0, "dropped_chunks": 0}
        stats = capture.stats()
        stats["available"] = True
        return stats

    def read_capture(
        self,
        uid: str,
        since: int = 0,
        max_bytes: int = RTT_CAPTURE_MAX_BYTES,
        channel: Optional[int] = None,
    ) -> dict:
        """读取上行缓存（供 REST / CLI）。

        RTT 未启动但存在历史缓存（例如 start → stop 后回看）时仍返回数据，
        由 ``running`` 字段告知会话是否仍在采集。
        """
        capture = self._captures.get(uid)
        if capture is None:
            return {
                "success": False,
                "error": "RTT 会话未启动：请先执行 `omni rtt start`（或 POST /api/probes/{uid}/rtt/start）",
            }
        result = capture.read(since=since, max_bytes=max_bytes, channel=channel)
        result.update({
            "success": True,
            "uid": uid,
            "running": self.is_running(uid),
            "channel": channel,
        })
        return result

    def wait_capture(self, uid: str, since: int, timeout: float = 0.05) -> bool:
        """Wait until capture seq grows; lets Monitor consume without polling."""
        capture = self._captures.get(uid)
        if capture is None:
            return False
        return capture.wait_for_new(since, timeout)

    def is_running(self, uid: str) -> bool:
        """RTT 是否正在运行"""
        with self._global_lock:
            session = self._sessions.get(uid)
        return session is not None and session.running.is_set()

    def stop(self, uid: str, reason: str = "user") -> dict:
        """停止 RTT（同时取消仍在进行的启动）

        Args:
            reason: 停止原因，传递给前端用于 UI 反馈
                "user" - 用户手动停止
                "flash" - Flash 操作前自动停止（固件下载后 RTT 控制块失效）
                "disconnected" - 探针断开

        实现要点：
        - 先取消 ``_starting`` 令牌，让仍在扫描/复位等待的启动线程尽快退出，
          不会在 stop 之后又把会话装回来（用户看到的"停了又自己启动/状态错乱"）；
        - 只等轮询线程很短时间：线程可能正卡在一次 DLL 读里，join 太久没有意义，
          它持有 session 对象，醒来会因 ``stop`` 置位/会话被替换而自行退出。
        """
        with self._global_lock:
            token = self._starting.pop(uid, None)
            session = self._sessions.pop(uid, None)
        if token is not None:
            token.cancel.set()
        if session is not None:
            session.running.clear()
            session.stop.set()
            thread = session.thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=1.0)
            native_link = getattr(session, "native_link", None)
            if native_link is not None:
                try:
                    native_link.rtt_stop()
                except Exception:
                    pass
                session.native_link = None

        _log_rtt("info", f"RTT: stopped (reason={reason})")
        event_manager.emit("rtt.stopped", {"uid": uid, "reason": reason})
        return {"success": True}

    def _on_device_reset(self, data: dict) -> None:
        """处理 ``device.reset``：立即作废当前 RTT 会话。

        复位后原控制块地址属于上一段固件运行周期，继续轮询只会读到旧内存。
        这里丢到后台线程执行，避免 stop() 的 join(1s) 拖慢复位请求的 HTTP 响应。
        """
        uid = (data or {}).get("uid")
        if not uid:
            return
        with self._global_lock:
            active = uid in self._sessions or uid in self._starting
        if not active:
            return
        threading.Thread(target=self.stop, args=(uid, "reset"), daemon=True).start()

    def get_cb_address(self, uid: str) -> Optional[int]:
        """当前会话使用的控制块地址（无会话返回 None）。"""
        with self._global_lock:
            session = self._sessions.get(uid)
        return session.cb_address if session is not None else None

    def cleanup_probe(self, uid: str) -> None:
        """探针生命周期结束：停止会话并丢弃该探针的缓存/复位标记。

        由 probe_registry.teardown 统一调用，避免断开时漏清某个模块的状态。
        """
        with self._global_lock:
            active = uid in self._sessions or uid in self._starting
        if active:
            self.stop(uid, reason="disconnected")
        with self._global_lock:
            self._captures.pop(uid, None)
            self._starting.pop(uid, None)
        with self._reset_events_lock:
            self._reset_events.pop(uid, None)

    def on_probe_disconnected(self, uid: str):
        """兼容入口：探针断开时清理 RTT 会话（内部转调 cleanup_probe）。"""
        self.cleanup_probe(uid)

    def cleanup_all(self):
        """清理所有 RTT 会话（应用退出时调用）"""
        with self._global_lock:
            uids = set(self._sessions) | set(self._starting)
        for uid in uids:
            self.stop(uid)
        # 历史缓存随进程退出一起释放，避免 uid 长期累积
        with self._global_lock:
            self._captures.clear()


# 全局单例
rtt_backend = RTTBackend()
