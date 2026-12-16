"""pyOCD 后端实现

基于 pyOCD 库实现 BackendInterface，提供 DAPLink 探针管理和 Flash 操作。
维护探针连接状态、会话生命周期，并支持热插拔检测。
"""

import time
import os
import array
import threading
import logging
from typing import Optional
from dataclasses import dataclass, field
from enum import Enum

from core.interface import BackendInterface, ProbeInfo, TargetInfo, FlashResult, FlashRegionInfo, SectorInfo, RamRegionInfo
from core.events import event_manager
from core.probe_registry import probe_registry

logger = logging.getLogger(__name__)


class FlashOperationCancelled(Exception):
    """内部信号：烧录/擦除途中用户请求取消，由操作外层 except 捕获转成 FlashResult。"""


# 拔出判定所需的连续缺失轮询次数（去抖）：CMSIS-DAP 探针连接成功后可能短暂
# 重新枚举（USB reset），并非真正拔出，需连续缺失多轮才判定为拔出。
# 每次轮询间隔 2s，2 轮=约 4s 确认时间。
REMOVAL_GRACE_POLLS = 2

# 一次连接尝试"仍算进行中"的时长（秒）。超过它仍没返回，基本可判定线程卡在
# J-Link DLL / USB 里（原生调用无法取消），允许用户重试；重试本身也受 DLL 锁
# 等待上限（core/jlink_lock.py）保护，不会无限挂起。
CONNECT_INFLIGHT_TTL = 45.0

#: USB 链路失效（底层 I/O 错误）的错误特征。
#:
#: pyusb 在 Windows 上把断链报成 ``OSError: [Errno 5] Input/Output Error``，而
#: 此时 pyOCD 的 session 对象仍然 ``is_open``，所以 ``session_healthy()`` 和状态
#: 枚举都发现不了；结果是 ``probe list`` 一直显示 connected，每条读写命令都重复
#: 报同一个 I/O 错误，只能靠重启后端或重新插拔恢复（实机报告 2026-12-16）。
LINK_FAULT_MARKERS = (
    "input/output error",
    "usberror",
    "libusb_error",
    "no such device",
    "device not configured",
    "broken pipe",
)


def is_link_fault(exc: BaseException) -> bool:
    """异常是否表示探针 USB 链路已失效（而不是目标/参数/算法错误）。"""
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 5:
        return True
    text = str(exc).lower()
    return any(marker in text for marker in LINK_FAULT_MARKERS)


def link_fault_hint(probe_uid: str | None = None) -> str:
    """链路失效后的可执行提示：原地 force 重连即可恢复，不必重启后端或拔插。"""
    uid = probe_uid or "<uid>"
    return (
        "探针 USB 链路已失效（底层 I/O 错误），当前会话不可用。"
        f"执行 `omni probe connect {uid} -t <目标型号> --force` 原地重连即可恢复，"
        "无需重启后端或重新插拔探针。"
    )


class ProbeState(Enum):
    """探针连接状态"""
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    ERROR = "error"


@dataclass
class ProbeSession:
    """探针会话信息"""
    uid: str
    session: object = None
    state: ProbeState = ProbeState.DISCONNECTED
    target_info: Optional[TargetInfo] = None
    connected_at: float = 0.0
    error: Optional[str] = None
    # 建立连接时使用的 pyOCD connect_mode（halt/attach/pre-reset/under-reset）。
    # 供"已连接且模式一致时复用会话、不再强制重连"判断使用。
    connect_mode: Optional[str] = None


# 会话关闭回调：供其他模块（如 zone）注册以清理其按 uid 维护的会话态（如断点表）。
# 在 pyOCD session 真正关闭后同步触发，线程由调用方保证（_close_session 在后台线程执行）。
_session_closed_handlers: list = []


def register_session_closed(handler):
    """注册会话关闭回调 handler(uid)"""
    _session_closed_handlers.append(handler)


class PyOCDBackend(BackendInterface):
    """pyOCD 后端实现"""

    # 默认目标型号（DAPLink 无法自动探测 MCU 型号，需指定）
    DEFAULT_TARGET = "stm32f407xg"

    def __init__(self):
        self._sessions: dict[str, ProbeSession] = {}
        self._lock = threading.Lock()
        # 按探针 UID 记录“关闭中”事件：断开时在后台线程关闭 session，
        # 供下一次连接等待旧 J-Link 句柄真正释放后再 open，避免并发抢占同一仿真器。
        self._close_events: dict[str, threading.Event] = {}
        self._known_probe_uids: set[str] = set()
        # 探针连续缺失轮询次数计数：CMSIS-DAP 探针（如 Geehy Link V2）连接成功后
        # 会在 USB 总线上短暂重新枚举（USB reset），导致误判为拔出。只有连续缺失
        # REMOVAL_GRACE_POLLS 次才真正判定拔出，避免误拆刚建立的会话。
        self._missing_polls: dict[str, int] = {}
        self._pending_target: str | None = None  # 连接时使用的目标型号
        self._probe_info_cache: dict[str, ProbeInfo] = {}  # 缓存探针初始信息（避免连接后名称变化）
        # Flash 操作的取消标志。
        # 历史实现只有一个 Event：如果用户在“没有操作进行”时点了取消，标志会一直留着，
        # 下一次 program/erase 在第一个分块就 Self-cancel（表现为“莫名失败”）。
        # 改为按操作序号打标：每次操作开始 _op_seq+1，取消只对当前序号有效。
        self._cancel_lock = threading.Lock()
        self._op_seq = 0
        self._cancel_for_op: int | None = None
        # 探针列表/状态快照：由监控线程每 2s 刷新，/api/probes 等只读接口直接返回，
        # 不再逐请求做 USB 枚举（实机报告 P1-2：后端无响应时状态接口也一起阻塞）。
        self._states_snapshot: list[dict] | None = None
        self._states_at: float = 0.0
        # 调试/刷新协调锁（per-UID）由 ProbeContext 持有（见 get_op_lock）：
        # 用户调试操作阻塞获取，周期刷新 try-acquire，保证并发访问 pyOCD target 安全。

        # 正在进行的连接尝试（uid -> 开始时间 monotonic）。连接是原生阻塞调用，
        # 超时后线程无法取消；用它阻止用户连续重试时叠加更多卡死的线程。
        self._connect_inflight: dict[str, float] = {}
        # 健康探测"无法判定"告警节流（uid -> 上次告警 monotonic），避免每 2s 刷屏
        self._health_warn_at: dict[str, float] = {}

    # ── 探针扫描 ──────────────────────────────────────────────

    def cancel_operation(self):
        """取消正在进行的 Flash 操作（check_blank / read_back / erase / program）

        没有操作在跑时忽略请求：否则残留的取消标志会让下一次操作在首个分块就中止。
        """
        with self._cancel_lock:
            if self._op_seq <= 0:
                event_manager.log("warning", "当前没有正在进行的 Flash 操作，取消请求已忽略")
                return
            self._cancel_for_op = self._op_seq
        event_manager.log("warning", "操作取消请求已发送")

    def _begin_operation(self) -> None:
        """Flash 操作开始：推进操作序号，使此前的取消请求自然失效。"""
        with self._cancel_lock:
            self._op_seq += 1
            self._cancel_for_op = None

    def _check_cancel(self) -> bool:
        """检查当前操作是否被取消（只认本操作开始后发出的取消请求）"""
        with self._cancel_lock:
            if self._cancel_for_op is not None and self._cancel_for_op == self._op_seq:
                self._cancel_for_op = None
                return True
            return False

    def _flash_error(self, phase: str, exc: Exception, elapsed_ms: int,
                     detail: str = "", probe_uid: str | None = None) -> str:
        """把 pyOCD 的笼统异常包装成可定位的错误文本（实机报告 P3-3）。

        pyOCD 的 FlashLoader 在算法超时/目标掉电时会抛 "Unspecified error."，
        没有地址和阶段信息，CLI 只能看到一句无意义的话。这里补上阶段、对象与耗时，
        并针对最常见的笼统错误给出排查方向。

        USB 链路失效（``[Errno 5]``）单独处理：它不是 Flash 算法问题，重试也不会
        成功，必须 force 重连；顺带把会话状态标成 error，让 ``probe list`` 不再
        继续显示 connected。
        """
        msg = str(exc).strip() or type(exc).__name__
        hint = ""
        if is_link_fault(exc):
            if probe_uid:
                self.mark_link_fault(probe_uid, exc)
            hint = f"（{link_fault_hint(probe_uid)}）"
        elif msg.rstrip(".").strip().lower() == "unspecified error":
            hint = ("（pyOCD/Flash 算法未给出更多细节；请检查目标供电、SWD 频率与 Flash 算法是否匹配，"
                    "并查看后端日志 .backend.log）")
        ctx = f"，{detail}" if detail else ""
        return f"{phase}失败{ctx}，耗时 {elapsed_ms}ms：{msg}{hint}"

    def list_probes(self) -> list[ProbeInfo]:
        """返回所有可见探针（缓存初始信息，避免连接后名称变化）。

        Windows 上 WinUSB 探针被 pyOCD 会话独占打开后，ConnectHelper 枚举会
        看不到它（详见 detect_probe_changes 注释）。因此这里把"正持有活动会话
        但仍插着的探针"补充进来，避免会话建立后探针从设备列表/拔出检测中消失。

        线程安全：J-Link DLL 不是线程安全的（详见 core/jlink_lock.py），
        ``install_pylink_lock`` 已给每个 pylink 方法单独加锁；本函数不再用一把
        粗锁包住整段（含 CMSIS-DAP/USB）枚举，否则慢枚举会连带阻塞所有 J-Link 操作。
        """
        from pyocd.core.helpers import ConnectHelper

        result = []
        seen = set()

        # 注意：这里**不再**用 JLINK_DLL_LOCK 包住整个枚举。
        # 原因：pyOCD 的聚合枚举会把 J-Link 和 CMSIS-DAP（libusb/HID）一起扫一遍，
        # 后者在部分机器上会阻塞数秒甚至更久（实测卡在 HidD_SetFeature /
        # libusb_interrupt_transfer）。旧实现把这整段枚举放在 J-Link DLL 锁里，
        # 于是后台每 2s 一次的探针扫描会把所有 J-Link 操作（连接/RTT/烧录）挡在
        # 锁外，表现为"随机卡死、连接超时"。
        # 现在 pylink 调用本身已被 install_pylink_lock 逐个加锁（见 core/jlink_lock.py），
        # 不再需要外层粗锁；枚举慢只会拖慢探针列表刷新，不阻塞 J-Link。
        try:
            probes = ConnectHelper.get_all_connected_probes(blocking=False)
            for probe in probes:
                uid = probe.unique_id
                seen.add(uid)
                # 首次发现时缓存探针信息；已连接的探针 product_name 会变化，用缓存保持一致
                if uid not in self._probe_info_cache:
                    info = ProbeInfo(
                        uid=uid,
                        vendor=probe.vendor_name or "Unknown",
                        product=probe.product_name or "Unknown",
                        vid=getattr(probe, 'vid', 0) or 0,
                        pid=getattr(probe, 'pid', 0) or 0,
                        serial=getattr(probe, 'serial_number', None) or uid,
                    )
                    self._probe_info_cache[uid] = info
                result.append(self._probe_info_cache[uid])
        except Exception as exc:
            # DLL 忙/卡死（JLinkDllBusy）或枚举瞬时失败：不要让后台监控线程
            # 反复抛异常，也不要误判"探针全没了"——退回缓存信息。
            logger.debug("Probe enumeration skipped: %s", exc)
            result.extend(self._probe_info_cache.values())
            seen.update(self._probe_info_cache)

        # 补上"我们正持有会话、但被枚举隐藏"的探针（用缓存的初始信息）。
        # 判定条件不限于 CONNECTED：只要还有底层会话对象就不要让探针从列表消失，
        # 否则前端会把它当成"未连接/已拔出"，而实际调试仍在进行。
        with self._lock:
            session_ids = {uid for uid, s in self._sessions.items()
                           if s.state == ProbeState.CONNECTED or s.session is not None}
        for uid in session_ids - seen:
            if uid in self._probe_info_cache:
                result.append(self._probe_info_cache[uid])

        return result

    def get_probe_states(self) -> list[dict]:
        """返回所有探针及其连接状态（会做一次硬件枚举，慢）。

        调用方若是 HTTP 只读接口，应优先用 ``get_cached_probe_states()``。
        """
        probes = self.list_probes()
        states = self._build_probe_states(probes)
        with self._lock:
            self._states_snapshot = states
            self._states_at = time.time()
        return states

    def _build_probe_states(self, probes: list[ProbeInfo]) -> list[dict]:
        """由已枚举到的探针列表拼装状态（不触碰硬件）。

        额外附带 ``busy`` / ``activity``：供其他 OMNI 后端在接管探针前判断
        「空闲占用（可直接断开）」还是「正在操作（需用户确认）」。活动检测放在
        锁外执行，避免 RTT/Monitor 的查询拖慢状态快照。
        """
        entries = []
        with self._lock:
            for p in probes:
                session = self._sessions.get(p.uid)
                state = session.state.value if session else ProbeState.DISCONNECTED.value
                target = session.target_info if session else None
                entries.append((p, state, target, session.error if session else None))

        result = []
        for p, state, target, error in entries:
            activity = self._probe_activity(p.uid) if state == ProbeState.CONNECTED.value else None
            result.append({
                **p.__dict__,
                "state": state,
                "target": target.to_dict() if target else None,
                "busy": activity is not None,
                "activity": activity,
                # 失败原因（含 USB 链路失效的恢复提示）：没有它，列表只能显示
                # "error" 而说不出为什么、该怎么恢复。
                "error": error,
            })
        return result

    def _probe_activity(self, probe_uid: str) -> str | None:
        """返回该探针正在进行的操作描述；空闲返回 None。

        判定顺序：调试协调锁（flash / commander / 寄存器读取等）→ RTT 会话 →
        Monitor 采样。RTT 轮询用非阻塞方式拿锁，轮询间隙锁是空闲的，所以必须
        单独看它是否处于运行态。
        """
        lock = self.get_op_lock(probe_uid)
        if not lock.acquire(blocking=False):
            return "调试/Flash 操作进行中"
        lock.release()
        try:
            from core.rtt_backend import rtt_backend

            if rtt_backend.is_running(probe_uid):
                return "RTT 会话进行中"
        except Exception:  # noqa: BLE001
            pass
        try:
            from core.monitor_backend import monitor_backend

            if monitor_backend.is_running(probe_uid):
                return "变量监控进行中"
        except Exception:  # noqa: BLE001
            pass
        return None

    def get_cached_probe_states(self) -> list[dict]:
        """返回最近一次快照（由监控线程每 2s 刷新）。

        P1-2：后端被挂起的硬件操作拖住时，状态查询不应排队等锁/等 USB 枚举；
        首次调用（还没有快照）才做一次真实枚举。
        """
        with self._lock:
            snapshot = self._states_snapshot
        if snapshot is not None:
            return list(snapshot)
        return self.get_probe_states()

    # ── 热插拔检测 ──────────────────────────────────────────────

    def detect_probe_changes(self) -> tuple[list[ProbeInfo], list[str]]:
        """检测探针变化，返回 (新增探针列表, 消失探针uid列表)

        关键约束：Windows 上 WinUSB 探针被 pyOCD 会话独占打开后，
        ConnectHelper.get_all_connected_probes() 枚举不到它（实测验证：会话
        打开期间探针从枚举中消失，关闭会话后恢复）。因此：
          1. 我们正持有活动会话的探针一律视为"存在"，绝不判为拔出；
             否则刚建立的会话会被误拆（连接图标回退未连接）。
          2. 无会话的探针做去抖（debounce）：需连续缺失 REMOVAL_GRACE_POLLS
             次轮询才判为真正拔出，避免个别轮询的偶发抖动误报。
        """
        current_probes = self.list_probes()
        current_uids = {p.uid for p in current_probes}

        with self._lock:
            # 自愈：底层 pyOCD 会话仍处于打开状态、但状态被瞬态事件置成了非 CONNECTED
            # （实测：连接成功后状态偶发不是 CONNECTED）。若不纠正，监控会把该探针当成
            # "未占用"，在 WinUSB 独占导致枚举看不到它时误判拔出并移除，前端随即显示
            # 断开（但实际调试仍可用）。
            for uid, s in self._sessions.items():
                if s.state == ProbeState.CONNECTED or s.session is None:
                    continue
                try:
                    is_open = bool(getattr(s.session, "is_open", False))
                except Exception:
                    is_open = False
                if not is_open:
                    continue
                logger.warning(
                    "Session state self-healed: uid=%s %s -> connected (pyocd session open)",
                    uid, s.state.value,
                )
                s.state = ProbeState.CONNECTED
                s.error = None

            # 正持有活动会话的探针 = 物理上仍存在，即使枚举看不到。
            # 判定条件放宽为"有底层会话对象"：只要会话还在，就绝不判拔出；
            # 真实失联由 _probe_alive 的 DP 读失败转入去抖，而不是靠状态枚举。
            # 连接中只保护 TTL 内的尝试：卡死超过 TTL 的连接不应让探针永不判拔出。
            now_mono = time.monotonic()
            engaged = {uid for uid, s in self._sessions.items()
                       if s.state == ProbeState.CONNECTED
                       or s.session is not None
                       or (uid in self._connect_inflight
                           and now_mono - self._connect_inflight[uid] < CONNECT_INFLIGHT_TTL)}

            added = []
            removed = []

            # 1) 新出现的探针：本次存在且此前既不已知也非待确认拔除
            for p in current_probes:
                if p.uid not in self._known_probe_uids and p.uid not in self._missing_polls:
                    added.append(p)
                    self._known_probe_uids.add(p.uid)

            # 2) 处理缺失/重新出现
            for uid in list(self._known_probe_uids):
                if uid in current_uids:
                    # 枚举可见：存在，恢复，清除待确认拔除计数
                    self._missing_polls.pop(uid, None)
                elif uid in engaged:
                    # 枚举隐藏但有会话（独占打开属正常现象）：做一次轻量健康探测，
                    # 只有明确失联时才进入下方去抖，避免把正常运行中的会话误拆。
                    if self._probe_alive(uid):
                        self._missing_polls.pop(uid, None)
                        continue
                    logger.info("Probe health check failed (engaged): uid=%s cached=%s",
                                uid, uid in self._probe_info_cache)
                else:
                    # 诊断：枚举缺失且既无会话也非连接中。记录会话状态，便于定位
                    # "连接成功后状态却不是 connected" 这类误判。
                    si = self._sessions.get(uid)
                    if si is not None and self._missing_polls.get(uid, 0) == 0:
                        logger.info(
                            "Probe not enumerated while session exists: uid=%s state=%s "
                            "has_session=%s backend=%s",
                            uid, si.state.value, si.session is not None, id(self),
                        )
                # 枚举缺失且（无会话 或 健康探测失联）：累计去抖，达阈值才确认拔出
                self._missing_polls[uid] = self._missing_polls.get(uid, 0) + 1
                if self._missing_polls[uid] >= REMOVAL_GRACE_POLLS:
                    si = self._sessions.get(uid)
                    # 携带全部会话键/状态：用于定位"会话明明存在却 engaged=False"（如 uid
                    # 字符串不一致、状态被误置、或监控拿到了另一个 backend 实例）
                    sess_dump = {u: s.state.value for u, s in self._sessions.items()}
                    logger.info(
                        "Probe removal confirmed: uid=%s engaged=%s cached=%s "
                        "missing_polls=%d session_state=%s sessions=%s inflight=%s backend=%s",
                        uid, uid in engaged, uid in self._probe_info_cache,
                        self._missing_polls[uid],
                        si.state.value if si else None, sess_dump,
                        list(self._connect_inflight), id(self),
                    )
                    event_manager.log(
                        "info",
                        f"Probe removal confirmed: {uid} "
                        f"(engaged={uid in engaged}, cached={uid in self._probe_info_cache}, "
                        f"missing_polls={self._missing_polls[uid]})",
                    )
                    removed.append(uid)
                    self._known_probe_uids.discard(uid)
                    self._missing_polls.pop(uid, None)
                    self._probe_info_cache.pop(uid, None)

        # 同一次枚举顺带刷新状态快照：/api/probes、/api/probes/states 直接读快照，
        # 不再各自触发 USB 枚举（P1-2）。
        states = self._build_probe_states(current_probes)
        with self._lock:
            self._states_snapshot = states
            self._states_at = time.time()

        return added, removed

    def _set_session_state(self, session_info: ProbeSession,
                           state: ProbeState, reason: str) -> None:
        """更新会话状态并记录迁移（调用方必须持有 self._lock）。

        统一收口状态写入：此前多处直接赋值，状态被意外改写时没有任何痕迹，
        导致"会话明明还在跑、状态却不是 connected"难以定位。
        """
        prev = session_info.state
        session_info.state = state
        if prev != state:
            # 会话状态变了，旧快照即过期：/api/probes 若继续返回旧快照，前端可能用它
            # 覆盖刚收到的 probe.connected 事件（实机：连接后列表仍显示 connecting，
            # 连接图标一直是"未连接"）。丢弃快照，下次查询强制重建。
            self._states_snapshot = None
            logger.info(
                "Session state: uid=%s %s -> %s (%s, backend=%s)",
                session_info.uid, prev.value, state.value, reason, id(self),
            )

    def _probe_alive(self, probe_uid: str) -> bool:
        """轻量健康探测：区分 WinUSB 独占隐藏（仍在线）与物理拔出（失联）。

        仅对"枚举缺失但有会话"的探针调用。借助 op_lock 非阻塞加锁做一次
        底层访问（避免与 API 调试操作并发污染 DAP）；探测失败视为失联。
        状态枚举不参与判定：只要底层会话对象仍在打开状态，就按实际链路探测，
        避免状态被瞬态事件误置时把正常会话判成拔出。

        必须用 DP IDR 读（probe.read_dp）而不是 core 寄存器读：
          1. pyOCD 没有 target.read_core_registers()（只有 read_core_registers_raw），
             旧实现每次调用都抛 AttributeError，探测恒定失败；
          2. 读 core 寄存器要求 core 处于 halt，目标一旦在运行也必然失败。
        两者都会把"连接正常、只是被 WinUSB 独占而从枚举里消失"的探针误判为物理
        拔出，约 4s 后自动拆掉会话（表现为连上后自动断开）。DP 访问只要求探针与
        目标的 SWD 链路可用，探针真正拔出时底层 USB 传输才会抛异常。
        """
        with self._lock:
            session_info = self._sessions.get(probe_uid)
        if session_info is None:
            return False
        py_session = getattr(session_info, "session", None)
        if py_session is None:
            return False
        # 会话已关闭（close 完成）说明不是"独占隐藏"，无需再做 DP 读
        try:
            if not bool(getattr(py_session, "is_open", True)):
                return False
        except Exception:
            pass
        op_lock = self.get_op_lock(probe_uid)
        if op_lock is None or not op_lock.acquire(blocking=False):
            # 正被 API 使用（大概率仍在枚举/操作中）：保守视为在线，避免误拆正常会话
            return True
        try:
            probe = getattr(py_session, "probe", None)
            target = getattr(py_session, "target", None)
            last_exc: Exception | None = None
            # 连续两次探测：USB 链路偶发争用（与 250ms 状态轮询同用一条 ST-Link 链路）
            # 会产生瞬时错误，单次失败不足以判定拔出。
            for attempt in range(2):
                try:
                    if probe is not None:
                        probe.read_dp(0x00)  # 读 DP IDR：不要求 core 暂停
                    elif target is not None:
                        target.read_core_registers_raw(["pc"])
                    else:
                        return False
                    return True
                except NotImplementedError:
                    # 个别探针后端未实现 DP 读：保守视为在线，避免误拆
                    logger.debug("Probe health check: DP read unsupported, assume alive (uid=%s)",
                                 probe_uid)
                    return True
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    if attempt == 0:
                        time.sleep(0.2)
            assert last_exc is not None
            # 区分"探针真的没了"与"链路暂时不可用"：
            #   - 物理拔出 → USB 层报 ENODEV / "No such device" / ProbeDisconnected
            #   - USB 忙/超时/并发争用 → 超时、"Entity not found"（libusb 瞬时错误）等
            # 只有明确的"设备消失"信号才判拔出；其余一律视为无法判定 → 仍在线。
            # （Windows libusb 的 "Entity not found" 是常见的瞬时错误，不能当成拔出。）
            text = f"{type(last_exc).__name__} {last_exc}".lower()
            if ("no such device" in text or "enodev" in text
                    or "disconnected" in text):
                logger.info("Probe health check: device gone (uid=%s): %s: %s",
                            probe_uid, type(last_exc).__name__, last_exc)
                # 同步到 UI 日志，便于用户侧直接看到判定原因
                event_manager.log(
                    "warning",
                    f"Probe health check failed ({probe_uid[:16]}): "
                    f"{type(last_exc).__name__}: {last_exc}",
                )
                return False
            logger.info("Probe health check inconclusive (uid=%s): %s: %s",
                        probe_uid, type(last_exc).__name__, last_exc)
            now = time.monotonic()
            if now - self._health_warn_at.get(probe_uid, 0.0) >= 10.0:
                self._health_warn_at[probe_uid] = now
                event_manager.log(
                    "warning",
                    f"Probe health check inconclusive ({probe_uid[:16]}): "
                    f"{type(last_exc).__name__}: {last_exc}",
                )
            return True
        finally:
            op_lock.release()

    # ── 连接管理 ──────────────────────────────────────────────

    def connect(self, probe_uid: str, target: str | None = None,
                interface: str = "swd", speed: int | None = None,
                connect_mode: str | None = None, force: bool = False,
                device: str | None = None,
                packs: list[str] | None = None) -> bool:
        """连接指定探针（**同一探针同一时刻只允许一个连接尝试**）。

        为什么需要这个闸门：``pyocd``/``pylink`` 的 ``open()`` 是原生阻塞调用，
        HTTP 层超时（前端 30s / 后端 20s）根本不会真的终止它。旧实现超时后把
        线程丢在后台不管，用户看到"timeout of 10000ms exceeded"就又点一次，
        于是每次重试都再起一个线程去抢同一把 J-Link DLL 锁 / 同一个 USB 句柄：
        线程越积越多，全都永久卡在 DLL 里，最后连关闭、断开、其他探针操作也排队，
        整个后端失去响应（实机报告："多次连接和断开 jlink 后残留，再也连不上"）。

        现在：同一探针的连接尝试带时间戳登记；上一次还没返回时，新请求立即失败并
        给出可执行的提示，不再制造新的僵尸线程。TTL 之后允许重试（此时 DLL 锁
        等待上限会保证重试在有限时间内返回，而不是无限挂起）。
        """
        # pylink 用 PID 锁文件防重入；Windows 的 PID 复用会让"上次异常退出的锁"
        # 永久挡住 open()（报 J-Link is already open，拔插探针也无效）。
        # 每次连接前清一次陈旧锁，真正的持有者（python/omni）不会被误删。
        try:
            from core.jlink_lock import clear_stale_pylink_lock

            cleared = clear_stale_pylink_lock(int(probe_uid))
            if cleared:
                logger.warning("Cleared stale pylink lock: %s", cleared)
        except (TypeError, ValueError):
            pass

        now = time.monotonic()
        with self._lock:
            started = self._connect_inflight.get(probe_uid)
            if started is not None and now - started < CONNECT_INFLIGHT_TTL:
                waited = now - started
                msg = (f"上一次连接尝试仍未返回（已 {waited:.0f}s），探针可能被卡住的 "
                       "J-Link 调用占用。请稍候重试；若持续失败，请重启后端"
                       "（omni backend stop）或重新插拔探针。")
                session_info = self._sessions.get(probe_uid)
                if session_info is None:
                    session_info = ProbeSession(uid=probe_uid)
                    self._sessions[probe_uid] = session_info
                self._set_session_state(
                    session_info, ProbeState.ERROR, "connect rejected: previous attempt running")
                session_info.error = msg
                probe_registry.mark_error(probe_uid, msg)
                logger.warning("Connect to %s rejected: previous attempt still running", probe_uid)
                return False
            self._connect_inflight[probe_uid] = now

        # 连接开始即建立/复用该探针的生命周期上下文：连接失败时保留 error 态供 UI
        # 展示，成功后由 mark_connected 推进到 connected 并递增固件代际号。
        probe_registry.begin_connect(probe_uid, {
            "target": target, "interface": interface, "speed": speed,
            "connect_mode": connect_mode,
        })
        ok = False
        try:
            ok = self._connect_impl(probe_uid, target=target, interface=interface,
                                    speed=speed, connect_mode=connect_mode,
                                    force=force, device=device, packs=packs)
        finally:
            with self._lock:
                if self._connect_inflight.get(probe_uid) == now:
                    self._connect_inflight.pop(probe_uid, None)
                session_info = self._sessions.get(probe_uid)
            if ok and session_info is not None:
                info = session_info.target_info
                probe_registry.mark_connected(
                    probe_uid, info.to_dict() if info is not None else None)
            elif not ok:
                probe_registry.mark_error(
                    probe_uid, getattr(session_info, "error", None) if session_info else None)
        return ok

    def _connect_impl(self, probe_uid: str, target: str | None = None,
                      interface: str = "swd", speed: int | None = None,
                      connect_mode: str | None = None, force: bool = False,
                      device: str | None = None,
                      packs: list[str] | None = None) -> bool:
        """连接指定探针

        Args:
            probe_uid: 探针唯一 ID
            target: 目标型号（如 stm32f407xg），None 则使用默认
            interface: 调试接口 "swd" 或 "jtag"
            speed: 时钟频率 (Hz)，None 则使用默认
            connect_mode: 连接模式，None 则使用默认 'attach'
                - attach: 附加模式，不复位、不暂停，保持目标当前状态（默认，推荐用于故障分析）
                - halt: 复位并暂停在复位向量
                - pre-reset: 连接前执行复位
                - under-reset: 拉低复位线时连接（用于深度睡眠/被锁目标）
            force: 是否强制重连。为 True 时即使已连接也会关闭旧会话并以新参数重连
                （用于切换连接模式，如 Zone 会话的 attach/halt 绑定）。
            device: J-Link 目标设备名（如 G32F463XC），None 则不用或走接口默认。
                对 J-Link 探针，SWD 也必须设置 jlink.device 才会建立目标连接
                （否则 pyOCD 只调 coresight_configure()，目标 target_connected=False，
                表现为"连不上"，实际是 J-Link 根本没做设备连接）。
            packs: 临时挂载的 .pack 路径列表（pyOCD `--pack` 语义）。只注册到
                当前后端进程的 TARGET，不复制文件、不写设备库；后端重启后失效。
                当前会话内已注册的型号后续连接无需重复传入。
        """
        from pyocd.core.helpers import ConnectHelper

        # 临时挂包：在任何硬件动作之前完成注册。API 层已做一次预加载/超时，
        # 这里通常命中缓存；失败时不拆已有会话，直接返回 False。
        if packs:
            try:
                from core.pack_manager import ensure_pack_targets
                loaded = ensure_pack_targets(packs)
                if loaded:
                    event_manager.log("info", "Attached CMSIS-Pack: " + ", ".join(
                        os.path.basename(p) for p in loaded))
            except Exception as e:
                logger.error("Failed to attach CMSIS-Pack %s: %s", packs, e)
                event_manager.log("error", f"Failed to attach CMSIS-Pack: {e}")
                return False

        # 已连接且连接模式没变：直接复用会话，不再关闭-重开。
        # Zone 启动会话时会带 force=True 请求"绑定连接模式"，但若当前连接本来就是
        # 同一模式，重连纯属多余：Windows 下 WinUSB 探针关闭旧会话再重新 open 可能
        # 长时间等待甚至超时，而目标本来就在线。只有模式确实不同才需要重连。
        requested_mode = connect_mode or 'halt'
        with self._lock:
            existing = self._sessions.get(probe_uid)
            if existing and existing.state == ProbeState.CONNECTED:
                # 只认"底层 session 仍处于打开状态"。目标板掉电/复位、探针被拔出后，
                # pyOCD 的 session 可能已被底层关闭，但我们自己记的 state 仍是
                # CONNECTED。旧实现在这里直接返回 True，导致界面显示已连接、实际
                # 每次操作都失败，随后的重试又撞上 already open。
                session_usable = False
                if existing.session is not None:
                    try:
                        session_usable = bool(existing.session.is_open)
                    except Exception:
                        session_usable = False
                if not session_usable:
                    logger.info(
                        "Connect: existing session for %s is stale (is_open=False), reconnecting",
                        probe_uid,
                    )
                elif not force or existing.connect_mode == requested_mode:
                    logger.info(
                        "Connect reused: uid=%s already connected (mode=%s, force=%s)",
                        probe_uid, existing.connect_mode, force,
                    )
                    return True

        # 等上一次断开的旧句柄真正释放后再重建连接。
        # 否则 J-Link 等探针会因旧 session.close() 尚未完成（在后台线程）而并发抢占
        # 同一仿真器，新 open() 报 "No emulator with serial number ... found"。
        self._wait_for_close(probe_uid)

        with self._lock:
            existing = self._sessions.get(probe_uid)
            old_session = existing.session if existing else None

            # 创建或更新会话记录
            session_info = ProbeSession(uid=probe_uid, state=ProbeState.CONNECTING)
            self._sessions[probe_uid] = session_info

        # 在锁外关闭旧会话（session.close() 可能耗时，避免阻塞其他探针操作）
        # 这是修复 JTAG 失败后 SWD 无法重连的关键步骤：
        # 即使旧会话的 session 字段为 None（_do_connect 中已关闭），
        # 也要清理可能残留的旧 session 对象。
        if old_session is not None:
            # 强制重连时关闭旧会话：恢复目标运行（resume_on_disconnect=True）。
            # 若保持 halted 断开，芯片会停在暂停/低功耗状态，后续重连常需手动复位才能恢复。
            # 加超时：close() 可能卡在原生 USB/DLL 调用里，不能把整个连接请求无限拖住。
            self._close_session_sync(probe_uid, old_session, timeout=5.0)
            event_manager.log("info", f"Closed stale session for {probe_uid} before reconnect")

        event_manager.log("info", f"Connecting to probe {probe_uid}...")

        # 确定目标型号
        target_override = target or self._pending_target or self.DEFAULT_TARGET

        # 构建 pyOCD 选项
        options = {
            # 启用延迟传输：将多个寄存器读写批量打包到 USB 包中，减少 USB 往返次数
            # 对 CMSIS-DAP v2 (WinUSB bulk) 提升尤为显著，读取速度可提升 5-10 倍
            'cmsis_dap.deferred_transfers': True,
            # 连接模式：默认 'halt'（与 pyOCD 原生默认一致，不影响 flash/Commander/RTT 等
            # 依赖"连接即复位并暂停"的原有行为）。
            # 故障分析等需要保留现场的场景，可在连接配置窗口手动选择 'attach'
            # （不复位、不暂停，保持目标当前状态）。
            # 烧录/擦除/读回等操作内部仍显式 reset_and_halt，不受连接模式影响。
            'connect_mode': connect_mode or 'halt',
        }
        # 默认 1MHz SWD 时钟（与前端默认值一致）。
        # 若探针不支持该频率，pyOCD 会自动选择最接近的支持值。
        actual_speed = speed if speed else 1000000
        options['frequency'] = actual_speed
        # 接口协议通过 dap_protocol 选项设置
        if interface == 'jtag':
            options['dap_protocol'] = 'jtag'
        else:
            options['dap_protocol'] = 'swd'
        # J-Link 设备名：显式传入优先；JTAG 走历史兼容的 STM32F4 配置。
        # 关键：SWD 下 J-Link 也必须设置 jlink.device 才会调用 JLink.connect(device)
        # 建立目标连接，否则 pyOCD 只调 pylink 的 coresight_configure()，
        # 目标 target_connected=False（表现为连不上，但探针/软件层都正常）。
        # SWD 的 device 名由前端 J-Link 输入框提供（如 G32F463XC）。
        if device:
            options['jlink.device'] = device
        elif interface == 'jtag':
            # JTAG 模式必须设置 jlink.device,触发 J-Link 固件执行完整 JTAG 链扫描和 DP 初始化。
            # 否则 pyOCD 走 low-level CoreSight 路径,pylink 的 coresight_configure() 会破坏
            # JTAG DP 访问(实测 DP IDR 变 0x00000000,内存读全零)。
            # APM32F407IG 与 STM32F407VG 的 CoreSight JTAG-DP ID 一致(0x4BA00477),
            # JTAG 链结构相同,可借用 STM32F4 设备配置。
            # 配合 jlink_probe.py 中对 coresight_configure() 的条件跳过使用。
            options['jlink.device'] = 'STM32F407VG'

        # 连接超时（秒）。目标未 reset 或无响应时，pyOCD 内部 DP 连接会重试 4 次 SWJ 序列，
        # 可能阻塞数秒到数十秒。用线程池 + future.result(timeout) 强制中断。
        # CMSIS-DAP v1 (HID) 单包仅 64B、轮询慢，完整 SWJ 序列需更长时间，故放宽到 15s。
        CONNECT_TIMEOUT = 15.0
        # JTAG 连接失败时的降速重试频率（Hz）
        JTAG_FALLBACK_SPEED = 1000000

        # 探针类型前缀：pyOCD 的 DebugProbeAggregator 支持 "jlink:<serial>" 形式，
        # 只在对应后端里查找。这一点很关键——不加前缀时，即使目标就是 J-Link，
        # `choose_probe` 仍会把 CMSIS-DAP 的 libusb/HID 枚举跑一遍；实测该枚举会在
        # HidD_SetFeature / libusb_interrupt_transfer 里阻塞十几秒到永远，于是
        # “J-Link 连接超时”其实卡在完全不相关的 DAPLink 枚举上（py-spy 栈已确认）。
        # 是否加前缀只看探针自身类型，不能因为传入了 device 就认定是 J-Link：
        # 内置设备库里的型号都带 jlink_device 字段，API 层会给 CMSIS-DAP 探针
        # 也兜底传入 device。若据此加 "jlink:" 前缀，DebugProbeAggregator 只在
        # J-Link 后端里查找，CMSIS-DAP 探针永远匹配不到，connect 直接返回
        # None 并报 "Probe xxxx not found"（内置型号连不上、DFP 导入型号正常的根因）。
        probe_type_prefix = ""
        cached_info = self._probe_info_cache.get(probe_uid)
        looks_jlink = cached_info is not None and (
            "jlink" in (cached_info.product or "").lower()
            or "segger" in (cached_info.vendor or "").lower())
        if looks_jlink:
            probe_type_prefix = "jlink:"

        # CMSIS-DAP + JTAG：STM32/APM32 的 F1/F2/F4 系列在 JTAG 模式下链上有两级 TAP
        # （CPU TAP IRLen=4 + 边界扫描 BS TAP IRLen=5，总 IR=9）。pyOCD 默认只按单器件 4 位
        # 配置，DAP_JTAG_Configure 与真实链不符会让 DP 访问全部失败（实机 APM32F407 复现：
        # "Unexpected ACK 0"）。J-Link 由固件按 jlink.device 自行扫描链，无需该选项。
        if interface == 'jtag' and not looks_jlink:
            jtag_target = (target_override or device or '').lower()
            if jtag_target.startswith(('stm32f1', 'stm32f2', 'stm32f4',
                                       'apm32f1', 'apm32f2', 'apm32f4')):
                options['cmsis_dap.jtag_irlens'] = '4,5'

        def _do_connect(freq: int, proto: str):
            """实际的连接逻辑，在线程池中执行"""
            opts = dict(options)
            opts['frequency'] = freq
            opts['dap_protocol'] = proto
            sess = ConnectHelper.session_with_chosen_probe(
                blocking=False,
                unique_id=f"{probe_type_prefix}{probe_uid}",
                target_override=target_override,
                init_board=False,
                options=opts,
            )
            if sess is None:
                return None
            try:
                sess.open()
                return sess
            except Exception:
                # 连接失败时必须关闭 session，释放 USB 句柄。
                # 否则探针会被锁定，后续重连（如 JTAG 失败后切换 SWD）
                # 会因探针被占用而失败，只能物理拔插。
                try:
                    sess.options.set('resume_on_disconnect', False)
                    sess.close()
                except Exception:
                    pass
                raise

        session = None
        last_error = None
        # 连接超时后，worker 线程无法取消；如果它之后才把 session 打开，必须把
        # 这个"迟到"的会话关掉，否则探针会一直被一个没人持有的会话占用（表现为
        # 后面所有连接都失败、只能重启后端/拔插）。
        def _late_flag() -> dict:
            return {"timed_out": False, "closed": False}

        def _close_late_session(fut, flag):
            # 只处理"已经结束"的 future：done_callback 里一定成立；超时路径里调用时
            # 必须显式检查 fut.done()，绝不能在这里 result() 阻塞——那会把 HTTP
            # 线程重新拖回原生调用，等于没超时（实机复现：请求卡到 30s+）。
            if not flag["timed_out"] or flag["closed"] or not fut.done():
                return
            if fut.cancelled():
                return
            flag["closed"] = True
            try:
                late = fut.result()
            except Exception:
                return
            if late is None:
                return
            try:
                late.options.set('resume_on_disconnect', False)
            except Exception:
                pass
            try:
                late.close()
                event_manager.log("warning",
                                  "连接在超时后才完成，已自动关闭迟到的会话（释放探针）")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to close late session: %s", exc)

        try:
            import concurrent.futures
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            try:
                timeout_flag = _late_flag()
                future = executor.submit(_do_connect, actual_speed, interface)
                future.add_done_callback(lambda f: _close_late_session(f, timeout_flag))
                try:
                    session = future.result(timeout=CONNECT_TIMEOUT)
                except concurrent.futures.TimeoutError:
                    timeout_flag["timed_out"] = True
                    future.cancel()
                    # 极小概率：设置标志前 worker 刚好完成，done_callback 已按"未超时"
                    # 跳过；这里补一次，确保迟到的会话一定被关闭。
                    _close_late_session(future, timeout_flag)
                    last_error = f"连接超时（{int(CONNECT_TIMEOUT)}秒），目标可能未上电或未复位"
                    event_manager.log("error", f"Connection timeout: {last_error}")
                except Exception as e:
                    last_error = str(e)
                    # JTAG 模式下通信失败，降速重试
                    if interface == 'jtag':
                        # JTAG 通信失败的常见原因：
                        # 1. JTAG 接线问题（TCK/TMS/TDI/TDO 未正确连接）
                        # 2. 目标芯片未上电或未复位
                        # 3. JTAG scan chain 未正确配置（多设备链）
                        # 4. 探针固件不支持 JTAG（部分 J-Link 型号）
                        if actual_speed > JTAG_FALLBACK_SPEED:
                            event_manager.log("warning",
                                              f"JTAG connect failed at {actual_speed}Hz: {e}; "
                                              f"retrying at {JTAG_FALLBACK_SPEED}Hz...")
                            fallback_flag = _late_flag()
                            try:
                                future2 = executor.submit(_do_connect, JTAG_FALLBACK_SPEED, interface)
                                future2.add_done_callback(
                                    lambda f: _close_late_session(f, fallback_flag))
                                session = future2.result(timeout=CONNECT_TIMEOUT)
                                if session is not None:
                                    last_error = None
                                    event_manager.log("info",
                                                      f"JTAG connected at fallback {JTAG_FALLBACK_SPEED}Hz")
                            except concurrent.futures.TimeoutError:
                                fallback_flag["timed_out"] = True
                                future2.cancel()
                                _close_late_session(future2, fallback_flag)
                                last_error = (f"JTAG 降速连接超时"
                                              f"（{int(CONNECT_TIMEOUT)}秒）")
                            except Exception as e2:
                                last_error = str(e2)
                        # JTAG 降速重试仍失败，提供明确的错误信息
                        if session is None:
                            last_error = (
                                f"JTAG 连接失败: {last_error}\n"
                                "可能原因：\n"
                                "1. JTAG 接线问题（检查 TCK/TMS/TDI/TDO/GND）\n"
                                "2. 目标芯片未上电或未复位\n"
                                "3. 探针不支持 JTAG 模式\n"
                                "建议：尝试使用 SWD 接口连接"
                            )
                            event_manager.log("error", f"JTAG connection failed: {last_error}")

            finally:
                # 不等待 worker 线程完成：DAPLink/USB 卡死时，
                # shutdown(wait=True) 会在此处阻塞，进而卡死 asyncio 事件循环。
                # wait=False 立即返回，让卡住的底层线程在后台自行结束。
                executor.shutdown(wait=False, cancel_futures=True)

            if session is None:
                # _do_connect 返回 None 表示探针未找到
                if last_error is None:
                    last_error = f"Probe {probe_uid[:16]} not found"
                    event_manager.log("error", last_error)
                    event_manager.emit("probe.disconnected", {"uid": probe_uid, "reason": "not_found"})
                else:
                    event_manager.emit("probe.disconnected", {"uid": probe_uid, "reason": "error"})
                with self._lock:
                    # 没有建立任何 session：回落到“未连接”，用户可直接重试，
                    # 不让探针卡在 error（错误文本仍保留在 session.error 供 API 透传）。
                    self._set_session_state(
                        session_info, ProbeState.DISCONNECTED, "connect returned no session")
                    session_info.error = last_error
                return False

            with self._lock:
                session_info.session = session
                self._set_session_state(session_info, ProbeState.CONNECTED, "connect succeeded")
                session_info.connect_mode = requested_mode
                session_info.connected_at = time.time()
                session_info.error = None

            # 获取目标信息
            target_info = self._extract_target_info(session)
            with self._lock:
                session_info.target_info = target_info

            event_manager.log("info", f"Connected to {probe_uid}")
            if target_info:
                event_manager.log("info", f"Target: {target_info.part_number} ({target_info.core})")

            # 诊断：输出 CMSIS-DAP 传输参数
            try:
                probe = session.probe
                link = getattr(probe, '_link', None)
                if link:
                    # is_bulk 在 _interface 上，不是 link 本身
                    iface = getattr(link, '_interface', None)
                    if iface is not None:
                        is_bulk = getattr(iface, 'is_bulk', False)
                        pkt_size = link.identify(link.ID.MAX_PACKET_SIZE) if hasattr(link, 'identify') else '?'
                        pkt_count = link.identify(link.ID.MAX_PACKET_COUNT) if hasattr(link, 'identify') else '?'
                        proto = "v2 (WinUSB bulk)" if is_bulk else "v1 (HID)"
                        event_manager.log("info", f"CMSIS-DAP {proto}, packet_size={pkt_size}, packet_count={pkt_count}, deferred=True")
            except Exception:
                pass

            event_manager.emit("probe.connected", {
                "uid": probe_uid,
                "target": target_info.to_dict() if target_info else None,
            })

            # force reconnect 成功后，旧 session 已关闭，commander 上下文残留的旧 session 引用
            # 会导致后续 commander_backend.execute("reset halt") 失败——它访问的是已关闭的旧
            # session 而非新 session。重置 commander 上下文，下次执行命令时自动重建新上下文。
            if force and old_session is not None:
                from core.commander_backend import commander_backend
                commander_backend.reset_context(probe_uid)

            return True

        except Exception as e:
            with self._lock:
                # 未拿到 session 的失败同样回落到 disconnected；已有 session 的异常
                # 仍标记 error，避免把“连着但状态异常”误报成未连接。
                self._set_session_state(
                    session_info,
                    ProbeState.DISCONNECTED if session is None else ProbeState.ERROR,
                    f"connect exception: {e}")
                session_info.error = str(e)
            event_manager.log("error", f"Connection failed: {e}")
            event_manager.emit("probe.disconnected", {"uid": probe_uid, "reason": "error"})
            return False

    def disconnect(self, probe_uid: str, wait: bool = False, timeout: float = 8.0) -> bool:
        """断开探针

        wait=True 时等待后台关闭完成再返回（底层 USB/DLL 关闭可能耗时数秒），
        确保返回时探针句柄已真正释放、立即对其他调试工具可用。前端保持默认
        False 不阻塞 UI；CLI 断开时用 True 保证「断开即释放」。
        """
        with self._lock:
            session_info = self._sessions.pop(probe_uid, None)
            # 用户显式断开 = 明确要求复位连接状态：清掉"连接进行中"标记，允许立刻重连。
            # （真卡死的原生线程仍受 DLL 锁等待上限保护，不会把新请求无限拖住。）
            self._connect_inflight.pop(probe_uid, None)
            # 会话已移除，旧快照过期，强制下次查询重建
            if session_info is not None:
                self._states_snapshot = None

        # 统一生命周期收口：标记断开 → 停 RTT/采样等子系统 → 移除探针上下文。
        # 先于底层 close 执行是安全的：轮询线程看到 is_connected=False 会自行退出，
        # 且能保证"断开即清理"，不依赖各模块各自监听 probe.disconnected。
        probe_registry.teardown(probe_uid, "disconnect")

        if session_info is not None:
            # 记录被断开的会话状态：帮助区分"用户主动断开"与"监控误判拔出"
            logger.info("Disconnect requested: uid=%s state=%s has_session=%s backend=%s",
                        probe_uid, session_info.state.value,
                        session_info.session is not None, id(self))

        if session_info and session_info.session:
            # 先通知前端探针已断开，UI 立即更新
            event_manager.emit("probe.disconnected", {"uid": probe_uid, "reason": "user"})

            # session.close() 耗时取决于底层 USB 通信，可能数秒。
            # 放入后台线程执行以避免阻塞前端，同时登记一个"关闭中"事件，
            # 供下一次连接（connect）等待旧句柄真正释放后再 open，
            # 避免 J-Link 等探针跑到一半就重建连接导致 "No emulator found"。
            import threading
            session = session_info.session
            close_event = threading.Event()
            with self._lock:
                self._close_events[probe_uid] = close_event
            t = threading.Thread(target=self._close_session,
                                 args=(probe_uid, session, close_event), daemon=True)
            t.start()
            if wait:
                self._wait_for_close(probe_uid, timeout)

        return True

    def _clear_hw_breakpoints(self, session):
        """清除目标 core 上的全部硬件断点（FPB）

        在关闭会话前显式调用，避免 stop session 后芯片残留断点。
        逐个 core 容错处理，单个失败不影响其余清理。
        """
        target = getattr(session, 'target', None)
        if target is None:
            return
        try:
            cores = getattr(target, 'cores', None) or [target.selected_core]
        except Exception:
            cores = []
        for core in cores:
            try:
                core.bp_manager.remove_all_breakpoints()
            except Exception:
                pass  # 单个 core 清理失败忽略，继续处理其余

    def _notify_session_closed(self, uid):
        """同步触发已注册的会话关闭回调（用于清理各模块按 uid 维护的会话态）"""
        for handler in _session_closed_handlers:
            try:
                handler(uid)
            except Exception:
                pass  # 单个回调失败不影响其余

    def _close_session_sync(self, uid: str, session, timeout: float = 5.0) -> bool:
        """在当前线程同步关闭旧会话，最多等待 ``timeout`` 秒。

        ``session.close()`` 会走原生 USB / J-Link DLL 调用，探针异常时可能永久
        阻塞；这里放到临时线程里执行，超时就让调用方继续尝试重连（旧实现同样
        无法取消，只会把 HTTP 请求一起拖死）。
        """
        if session is None:
            return True

        done = threading.Event()
        state: dict = {"error": None}

        def _run():
            try:
                try:
                    session.options.set('resume_on_disconnect', True)
                except Exception:  # noqa: BLE001
                    pass
                self._clear_hw_breakpoints(session)
                session.close()
            except Exception as exc:  # noqa: BLE001
                state["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=_run, daemon=True, name=f"close-{uid[:8]}")
        thread.start()
        finished = done.wait(timeout)
        if not finished:
            event_manager.log(
                "warning",
                f"旧会话关闭超时（{timeout:.0f}s），继续尝试重连：{uid}",
            )
        elif state["error"] is not None:
            logger.warning("Close stale session %s failed: %s", uid, state["error"])
        # 无论是否超时都通知各模块作废旧会话状态（继续持有已关闭的 session 更危险）
        self._notify_session_closed(uid)
        return bool(finished)

    def _close_session(self, uid, session, close_event=None):
        """后台关闭 pyOCD session，避免 blocking 前端"""
        try:
            # 断开时恢复目标运行，让芯片退出会话后 free-run，避免停在 halt/低功耗导致下次连接需手动复位。
            # 刻意不走 board.uninit()/target.disconnect()：它们内部会调 dp.power_down_debug()，
            # 而该步在本目标（J-Link + STM32F407 等）不响应掉电 ACK，会死等 5 秒超时才放弃，
            # 直接拖慢“断开→立即重连”。掉电对本目标并非必需，跳过即可。
            target = getattr(session, 'target', None)
            if target is not None:
                cores = list(getattr(target, 'cores', None) or [target.selected_core])
                for core in cores:
                    try:
                        # resume=True：恢复执行 + 清调试控制(DHCSR/DEMCR)，亚秒级
                        core.disconnect(resume=True)
                    except Exception:
                        pass
            # 清除目标上所有硬件断点（FPB），避免 stop session 后芯片残留断点
            self._clear_hw_breakpoints(session)
            probe = getattr(session, 'probe', None) or getattr(session, '_probe', None)
            if probe is not None and probe.is_open and probe.wire_protocol is not None:
                try:
                    probe.disconnect()
                except Exception:
                    pass
            if probe is not None and probe.is_open:
                try:
                    probe.close()
                except Exception:
                    pass
        except Exception as e:
            event_manager.log("warning", f"close session {uid[:16]} exception: {e}")
        finally:
            # 无论成败都通知旧句柄已释放，并清掉"关闭中"登记，允许下一次连接 proceed
            self._notify_session_closed(uid)
            with self._lock:
                # 仅当仍登记本事件的 event 时移除，避免误删新一次的关闭登记
                if self._close_events.get(uid) is close_event:
                    self._close_events.pop(uid, None)
            if close_event is not None:
                try:
                    close_event.set()
                except Exception:
                    pass

    def _wait_for_close(self, probe_uid: str, timeout: float = 8.0):
        """等待该探针上一次断开的后台关闭完成（如仍在进行），避免重建连接时抢占旧句柄。

        仅等待已登记的 close_event；无登记或已结束则立即返回。超时后不再等待，
        由 connect 的 open 超时兜底（J-Link DLL 会因旧句柄未释放而报错）。
        """
        with self._lock:
            ev = self._close_events.get(probe_uid)
        if ev is None:
            return
        try:
            ev.wait(timeout=timeout)
        except Exception:
            pass
        # 已不需要该登记，清理（connect 后续 self._lock 保护的新登记不受影响）
        with self._lock:
            if self._close_events.get(probe_uid) is ev:
                self._close_events.pop(probe_uid, None)

    def get_state(self, probe_uid: str) -> ProbeState:
        """获取探针连接状态"""
        with self._lock:
            session = self._sessions.get(probe_uid)
            return session.state if session else ProbeState.DISCONNECTED

    def is_connected(self, probe_uid: str) -> bool:
        """检查探针是否已连接"""
        return self.get_state(probe_uid) == ProbeState.CONNECTED

    def session_healthy(self, probe_uid: str) -> bool:
        """会话是否真的可用（状态为 CONNECTED 且 pyOCD session 仍处于打开状态）。

        与 ``is_connected`` 的区别：后者只看我们自己的状态字典。底层 session 可能
        已被外部工具关闭/目标失联，此时状态仍是 CONNECTED，直接读寄存器会得到
        "Target is not connected."（实机报告 P2-1）。
        """
        with self._lock:
            session_info = self._sessions.get(probe_uid)
            if session_info is None or session_info.state != ProbeState.CONNECTED:
                return False
            py_session = session_info.session
        if py_session is None:
            return False
        try:
            return bool(py_session.is_open)
        except Exception:
            return False

    def get_session_error(self, probe_uid: str) -> str | None:
        """最近一次连接失败的具体原因（供 API 透传，替代笼统的 Connection failed）。"""
        with self._lock:
            session_info = self._sessions.get(probe_uid)
            return session_info.error if session_info else None

    def mark_link_fault(self, probe_uid: str, error: BaseException | str) -> bool:
        """USB 链路失效时把会话标成 ERROR（只改状态与原因，不关会话）。

        为什么需要单独标记：断链后 pyOCD 的 session 仍然 ``is_open``，状态枚举与
        ``session_healthy()`` 都看不出问题，``probe list`` 会继续显示 connected，
        用户只能靠每条命令重复报 I/O 错误来发现（实机报告 2026-12-16）。标记为
        ERROR 后，后续命令快速失败，``probe connect --force`` 走既有流程关闭旧会话
        并重建（``_connect_impl`` 无条件关闭 old_session），无需重启后端。

        不在这里 close 会话：错误路径上做原生 USB 关闭可能再卡住一次，交给重连处理。
        """
        text = str(error).strip() or type(error).__name__
        message = f"{text}（{link_fault_hint(probe_uid)}）"
        with self._lock:
            session_info = self._sessions.get(probe_uid)
            if session_info is None or session_info.state == ProbeState.ERROR:
                return False
            self._set_session_state(session_info, ProbeState.ERROR, "usb link fault")
            session_info.error = message
        # 与 connect 失败路径一致：生命周期上下文同步成 error，供 /state 与其它后端对账
        probe_registry.mark_error(probe_uid, message)
        event_manager.log("error", f"USB link fault on {probe_uid[:16]}: {text}")
        return True

    def get_pending_target(self) -> str | None:
        """连接时使用的默认目标型号（由 set_target 记录）。"""
        return self._pending_target

    def abort_connect(self, probe_uid: str, error: str) -> None:
        """连接/设置目标超时后强制把会话标记为失效（HTTP 已返回，线程仍在跑）。

        pyOCD 的 open() 是原生阻塞调用，无法从 Python 侧取消；这里只做三件事：
        标记状态、保留错误、通知前端，让后续请求快速失败而不是继续排队。
        """
        with self._lock:
            session_info = self._sessions.get(probe_uid)
            if session_info is None:
                session_info = ProbeSession(uid=probe_uid)
                self._sessions[probe_uid] = session_info
            self._set_session_state(session_info, ProbeState.ERROR, "abort_connect")
            session_info.error = error
        probe_registry.mark_error(probe_uid, error)
        event_manager.log("error", f"Connect aborted: {error}")
        event_manager.emit("probe.disconnected", {"uid": probe_uid, "reason": "timeout"})

    def _get_session(self, probe_uid: str):
        """获取已连接的 pyOCD session，未连接则返回 None"""
        with self._lock:
            session_info = self._sessions.get(probe_uid)
            if not session_info or session_info.state != ProbeState.CONNECTED:
                return None
            return session_info.session

    def _extract_target_info(self, session) -> Optional[TargetInfo]:
        """从 pyOCD session 中提取目标芯片信息"""
        target = session.target
        if not target:
            return None

        flash_start = 0
        flash_size = 0
        page_size = 0
        sector_size = 0
        flash_regions_info: list[FlashRegionInfo] = []
        sectors_info: list[SectorInfo] = []
        ram_start = 0
        ram_size = 0
        ram_regions_info: list[RamRegionInfo] = []

        try:
            from pyocd.core.memory_map import MemoryType

            # Flash 区域
            flash_regions = [r for r in target.memory_map if r.type == MemoryType.FLASH]
            if flash_regions:
                first = flash_regions[0]
                flash_start = first.start
                page_size = getattr(first, 'page_size', 0) or 0
                sector_size = getattr(first, 'sector_size', 0) or 2048
                flash_size = sum(r.length for r in flash_regions)

                # 构建完整的 Flash 区域列表和扇区列表
                sector_index = 0
                for r in flash_regions:
                    r_sector_size = getattr(r, 'sector_size', 0) or 2048
                    r_page_size = getattr(r, 'page_size', 0) or page_size
                    r_is_boot = getattr(r, 'is_boot_memory', False)

                    flash_regions_info.append(FlashRegionInfo(
                        start=r.start,
                        length=r.length,
                        sector_size=r_sector_size,
                        page_size=r_page_size,
                        is_boot_memory=r_is_boot,
                    ))

                    # 该 region 内的所有扇区
                    for offset in range(0, r.length, r_sector_size):
                        sectors_info.append(SectorInfo(
                            index=sector_index,
                            address=r.start + offset,
                            size=r_sector_size,
                        ))
                        sector_index += 1

            # RAM 区域
            ram_regions = [r for r in target.memory_map if r.type == MemoryType.RAM]
            if ram_regions:
                ram_start = ram_regions[0].start
                ram_size = sum(r.length for r in ram_regions)
                # 构建完整的 RAM 区域列表
                for idx, r in enumerate(ram_regions):
                    ram_regions_info.append(RamRegionInfo(
                        start=r.start,
                        length=r.length,
                        is_default=(idx == 0),
                    ))
        except Exception:
            pass

        # 优先使用 session.options 中的 target_override
        try:
            part_number = session.options.get('target_override')
        except Exception:
            part_number = None
        if not part_number:
            part_number = getattr(target, 'part_number', None) or 'Unknown'

        # 获取 CPU 核心信息
        core = 'Unknown'
        try:
            # 优先使用 selected_core（pyOCD 新版 API）
            sel_core = getattr(target, 'selected_core', None)
            if sel_core is not None:
                core_type = type(sel_core).__name__
                # CortexM -> Cortex-M
                core_map = {
                    'CortexM': 'Cortex-M',
                    'CortexM4': 'Cortex-M4',
                    'CortexM7': 'Cortex-M7',
                    'CortexM0': 'Cortex-M0',
                    'CortexM0Plus': 'Cortex-M0+',
                }
                core = core_map.get(core_type, core_type)
            elif hasattr(target, '_core') and target._core is not None:
                core = str(target._core)
        except Exception:
            pass

        # 如果 core 仍是 Unknown，根据 part_number 推断
        if core == 'Unknown' and part_number != 'Unknown':
            if 'stm32f4' in part_number.lower() or 'apm32f4' in part_number.lower():
                core = 'Cortex-M4'
            elif 'stm32f1' in part_number.lower() or 'apm32f1' in part_number.lower():
                core = 'Cortex-M3'
            elif 'stm32l4' in part_number.lower():
                core = 'Cortex-M4'
            elif 'stm32h7' in part_number.lower():
                core = 'Cortex-M7'
            elif 'g32' in part_number.lower():
                core = 'Cortex-M0+'
            else:
                core = part_number

        # 读取 Core ID (DPIDR)
        core_id = ""
        try:
            # 方式1: target.dp.dpidr.idr（最直接）
            dp = getattr(target, 'dp', None)
            if dp is not None:
                dpidr_obj = getattr(dp, 'dpidr', None)
                if dpidr_obj is not None:
                    raw_idr = getattr(dpidr_obj, 'idr', 0)
                    if raw_idr:
                        core_id = f"0x{raw_idr:08X}"
            # 方式2: 通过 core -> ap -> dp -> dpidr
            if not core_id:
                sel_core = getattr(target, 'selected_core', None)
                if sel_core is not None:
                    ap = getattr(sel_core, 'ap', None)
                    if ap is not None:
                        dp = getattr(ap, 'dp', None)
                        if dp is not None:
                            dpidr_obj = getattr(dp, 'dpidr', None)
                            if dpidr_obj is not None:
                                raw_idr = getattr(dpidr_obj, 'idr', 0)
                                if raw_idr:
                                    core_id = f"0x{raw_idr:08X}"
        except Exception:
            pass

        # 读取 Device ID 和 Revision ID（DBGMCU_IDCODE 寄存器）
        # 地址 0xE0042000：bits[31:16]=Revision ID, bits[11:0]=Device ID
        device_id = ""
        revision_id = ""
        try:
            idcode = target.read32(0xE0042000)
            dev_id = idcode & 0xFFF  # 低 12 位
            rev_id = (idcode >> 16) & 0xFFFF  # 高 16 位
            device_id = f"0x{dev_id:03X}"
            revision_id = f"0x{rev_id:04X}"
            logger.info(f"DBGMCU_IDCODE @ 0xE0042000 = 0x{idcode:08X}, Device ID={device_id}, Revision ID={revision_id}")
        except Exception as e:
            logger.warning(f"Failed to read DBGMCU_IDCODE at 0xE0042000: {e}")

        return TargetInfo(
            part_number=part_number,
            core=core,
            flash_start=flash_start,
            flash_size=flash_size,
            page_size=page_size,
            sector_size=sector_size,
            core_id=core_id,
            device_id=device_id,
            revision_id=revision_id,
            endian="Little",
            flash_regions=flash_regions_info,
            sectors=sectors_info,
            ram_start=ram_start,
            ram_size=ram_size,
            ram_regions=ram_regions_info,
        )

    # ── 目标管理 ──────────────────────────────────────────────

    def get_target_info(self, probe_uid: str) -> Optional[TargetInfo]:
        """获取当前连接目标的芯片信息"""
        with self._lock:
            session_info = self._sessions.get(probe_uid)
            if session_info and session_info.target_info:
                return session_info.target_info

        session = self._get_session(probe_uid)
        if not session:
            return None

        target_info = self._extract_target_info(session)
        with self._lock:
            if probe_uid in self._sessions:
                self._sessions[probe_uid].target_info = target_info

        return target_info

    def set_target(self, probe_uid: str, part_number: str,
                   packs: list[str] | None = None) -> bool:
        """手动设置目标芯片型号（需要重新连接）

        packs 为可选的临时 .pack 路径列表；先注册成功再断开旧会话，
        避免坏包拆掉当前正常的连接。
        """
        if packs:
            try:
                from core.pack_manager import ensure_pack_targets
                loaded = ensure_pack_targets(packs)
                if loaded:
                    event_manager.log("info", "Attached CMSIS-Pack: " + ", ".join(
                        os.path.basename(p) for p in loaded))
            except Exception as e:
                logger.error("Failed to attach CMSIS-Pack %s: %s", packs, e)
                event_manager.log("error", f"Failed to attach CMSIS-Pack: {e}")
                return False

        self.disconnect(probe_uid)
        self._pending_target = part_number
        # set_target 直接重开会话（不走 connect()），这里同样接入探针生命周期上下文，
        # 否则 disconnect 已把上下文移除，新会话会没有 /state 快照、op_lock 也会退化。
        probe_registry.begin_connect(probe_uid, {"target": part_number})

        from pyocd.core.helpers import ConnectHelper

        event_manager.log("info", f"Setting target to {part_number}...")

        try:
            session = ConnectHelper.session_with_chosen_probe(
                blocking=False,
                unique_id=probe_uid,
                target_override=part_number,
            )
            if session is None:
                event_manager.log("error", f"Probe {probe_uid[:16]} not found")
                return False

            session.open()

            with self._lock:
                session_info = ProbeSession(
                    uid=probe_uid,
                    session=session,
                    state=ProbeState.CONNECTED,
                    connected_at=time.time(),
                    # set_target 使用 pyOCD 默认连接模式
                    connect_mode="halt",
                )
                session_info.target_info = self._extract_target_info(session)
                self._sessions[probe_uid] = session_info
                # 会话状态变化，旧快照过期
                self._states_snapshot = None

            info = session_info.target_info.to_dict() if session_info.target_info else None
            probe_registry.mark_connected(probe_uid, info)
            event_manager.log("info", f"Target set to {part_number}")
            event_manager.emit("probe.connected", {
                "uid": probe_uid,
                "target": info,
            })
            return True
        except Exception as e:
            logger.exception(f"Failed to set target {part_number}")
            event_manager.log("error", f"Failed to set target {part_number}: {e}")
            with self._lock:
                self._sessions[probe_uid] = ProbeSession(
                    uid=probe_uid,
                    state=ProbeState.ERROR,
                    error=str(e),
                )
            probe_registry.mark_error(probe_uid, str(e))
            return False

    # ── Flash 操作 ──────────────────────────────────────────────

    def erase(
        self,
        probe_uid: str,
        erase_type: str = "chip",
        address: int = 0,
        size: int = 0,
    ) -> FlashResult:
        """擦除 Flash"""
        self._begin_operation()
        session = self._get_session(probe_uid)
        if not session:
            return FlashResult(success=False, error="Not connected")

        start_time = time.time()
        erased_bytes = 0
        try:
            from pyocd.flash.flash import Flash
            from pyocd.core.memory_map import MemoryType

            # 擦除前复位并暂停目标，确保目标处于已知状态。
            # 目标可能正在运行用户代码，Flash 控制器状态未知，直接擦除
            # 会导致 flash algorithm 在目标上 HardFault（IPSR=3）。
            # 这与 pyocd erase CLI (subcommands/erase_cmd.py) 和
            # program() 方法的 pre_reset 行为一致。
            session.target.reset_and_halt()

            region = session.target.memory_map.get_boot_memory()
            if not region:
                return FlashResult(success=False, error="No flash memory found")

            flash = region.flash  # Flash 实例（非 FlashRegion）

            if erase_type == "chip":
                event_manager.log("info", "Erasing chip...")
                # 芯片可能由多个 FlashRegion 组成（如 STM32F407：64K + 64K + 896K），
                # get_boot_memory() 只返回第一个 region；全片擦除的字节数要按所有
                # FLASH region 求和，否则 bytes_erased 会误报成 64KB。
                chip_bytes = sum(
                    r.length for r in session.target.memory_map if r.type == MemoryType.FLASH
                ) or region.length
                # 使用 Flash.erase_all() 进行全片擦除
                flash.init(Flash.Operation.ERASE)
                try:
                    if flash.is_erase_all_supported:
                        event_manager.emit("flash.progress", {
                            "phase": "erase", "current": 0, "total": 1, "percent": 0,
                            "unit": "operations",
                        })
                        flash.erase_all()
                        erased_bytes = chip_bytes
                        event_manager.emit("flash.progress", {
                            "phase": "erase", "current": 1, "total": 1, "percent": 100,
                            "unit": "operations",
                        })
                    else:
                        # 不支持 erase_all 时，逐扇区擦除（仅 boot region）
                        sector_size = getattr(region, 'sector_size', 0) or 16384
                        total_sectors = region.length // sector_size
                        for i in range(total_sectors):
                            if self._check_cancel():
                                raise FlashOperationCancelled()
                            flash.erase_sector(region.start + i * sector_size)
                            event_manager.emit("flash.progress", {
                                "phase": "erase", "current": i + 1, "total": total_sectors,
                                "percent": round((i + 1) / total_sectors * 100, 2),
                                "unit": "sectors",
                            })
                        erased_bytes = region.length
                        event_manager.emit("flash.progress", {
                            "phase": "erase", "current": total_sectors, "total": total_sectors, "percent": 100,
                            "unit": "sectors",
                        })
                finally:
                    flash.uninit()
            elif erase_type == "sector_range":
                # 范围擦除：遍历 address ~ address+size 内的所有扇区
                # 关键：需要找到每个地址所在的 region，用 region.sector_size 对齐
                from pyocd.core.memory_map import MemoryType

                flash_regions = [r for r in session.target.memory_map if r.type == MemoryType.FLASH]
                end_addr = address + size
                event_manager.log("info", f"Erasing sectors 0x{address:08X}~0x{end_addr:08X}...")

                # 按 region 分组擦除，避免每扇区 init/uninit
                # 先找出需要擦除的地址范围，按 region 分组
                region_sectors: dict[int, list[int]] = {}
                cur = address
                while cur < end_addr:
                    region = None
                    for r in flash_regions:
                        if r.start <= cur < r.start + r.length:
                            region = r
                            break
                    if not region:
                        event_manager.log("warning", f"No flash region at 0x{cur:08X}, skipping")
                        cur += 0x1000
                        continue

                    sector_size = region.sector_size
                    sector_aligned = region.start + ((cur - region.start) // sector_size) * sector_size
                    # 只擦除范围内的扇区（sector_aligned 可能越界）
                    if sector_aligned >= end_addr:
                        break
                    region_key = id(region)
                    if region_key not in region_sectors:
                        region_sectors[region_key] = []
                    region_sectors[region_key].append(sector_aligned)
                    cur = sector_aligned + sector_size

                total_sectors = sum(len(v) for v in region_sectors.values())
                erased = 0

                for region_key, sector_addrs in region_sectors.items():
                    # 找到对应的 region 对象
                    region = None
                    for r in flash_regions:
                        if id(r) == region_key:
                            region = r
                            break
                    if not region:
                        continue

                    flash = region.flash
                    flash.init(Flash.Operation.ERASE)
                    try:
                        for addr in sector_addrs:
                            if self._check_cancel():
                                raise FlashOperationCancelled()
                            flash.erase_sector(addr)
                            erased += 1
                            erased_bytes += region.sector_size
                            event_manager.emit("flash.progress", {
                                "phase": "erase", "current": erased, "total": total_sectors,
                                "percent": round(erased / total_sectors * 100, 2) if total_sectors > 0 else 100,
                                "unit": "sectors",
                            })
                    finally:
                        flash.uninit()

                event_manager.emit("flash.progress", {
                    "phase": "erase", "current": total_sectors, "total": total_sectors, "percent": 100,
                    "unit": "sectors",
                })
            else:
                event_manager.log("info", f"Erasing sector at 0x{address:08X}...")
                event_manager.emit("flash.progress", {
                    "phase": "erase", "current": 0, "total": 1, "percent": 0,
                    "unit": "operations",
                })
                # 扇区擦除
                flash.init(Flash.Operation.ERASE)
                try:
                    flash.erase_sector(address)
                    erased_bytes = region.sector_size
                finally:
                    flash.uninit()
                event_manager.emit("flash.progress", {
                    "phase": "erase", "current": 1, "total": 1, "percent": 100,
                    "unit": "operations",
                })

            # 擦除完成后复位一次：与 Flash 算法/控制器状态解耦，保证紧接着的
            # blank-check / read / program 读到真实内容（复位前调试口可能读到旧值）。
            try:
                session.target.reset_and_halt()
            except Exception as e:
                event_manager.log("warning", f"Erase: 擦除后复位失败（后续读取可能不准确）: {e}")

            duration = int((time.time() - start_time) * 1000)
            event_manager.log("info", f"Erase complete ({duration}ms, {erased_bytes} bytes)")
            return FlashResult(success=True, duration_ms=duration, bytes_erased=erased_bytes)
        except FlashOperationCancelled:
            canceled_ms = int((time.time() - start_time) * 1000)
            event_manager.log("warning", f"Erase cancelled ({canceled_ms}ms)")
            return FlashResult(success=False, error="Operation cancelled by user", duration_ms=canceled_ms)
        except Exception as e:
            logger.exception("Erase failed")
            failed_ms = int((time.time() - start_time) * 1000)
            error_text = self._flash_error("擦除", e, failed_ms, probe_uid=probe_uid)
            event_manager.log("error", error_text)
            return FlashResult(
                success=False,
                error=error_text,
                duration_ms=failed_ms,
            )

    def program(
        self,
        probe_uid: str,
        file_path: str,
        verify: bool = True,
        reset: bool = True,
        base_address: int | None = None,
        data: str = "",
        erase: str = "sector",
    ) -> FlashResult:
        """烧录固件

        Args:
            file_path: 固件文件路径（与 data 二选一）
            data: base64 编码的固件数据（与 file_path 二选一）
            verify: 烧录后是否校验
            reset: 烧录后是否复位
            base_address: BIN 文件的烧录基地址
            erase: 擦除模式，"sector"（默认，只擦镜像覆盖的扇区）或 "chip"（整片）
        """
        self._begin_operation()
        session = self._get_session(probe_uid)
        if not session:
            return FlashResult(success=False, error="Not connected")

        # 如果提供了 base64 数据，写入临时文件
        temp_path = None
        if data:
            import base64 as b64mod
            import tempfile
            try:
                raw = b64mod.b64decode(data)
                # 创建临时 .bin 文件
                fd, temp_path = tempfile.mkstemp(suffix='.bin', prefix='flash_data_')
                with os.fdopen(fd, 'wb') as f:
                    f.write(raw)
                file_path = temp_path
            except Exception as e:
                return FlashResult(success=False, error=f"Failed to decode data: {e}")
        elif not file_path or not os.path.exists(file_path):
            return FlashResult(success=False, error=f"File not found: {file_path}")

        start_time = time.time()
        file_size = os.path.getsize(file_path)

        try:
            from pyocd.flash.file_programmer import FileProgrammer

            event_manager.log("info", f"Programming {file_size} bytes from {os.path.basename(file_path)}...")

            # 确定文件格式和基地址
            ext = os.path.splitext(file_path)[1].lower()
            kwargs = {}
            if ext == ".bin":
                # BIN 文件需要指定基地址：优先使用用户传入的，回退到 boot_memory
                if base_address is not None:
                    kwargs["base_address"] = base_address
                else:
                    region = session.target.memory_map.get_boot_memory()
                    if region:
                        kwargs["base_address"] = region.start
                event_manager.log("info", f"BIN file, base address: 0x{kwargs.get('base_address', 0):08X}")

            # 计算实际数据大小（HEX/ELF 文件大小 ≠ 数据大小）
            data_segments = self._extract_file_data(session, file_path, ext)
            actual_data_size = sum(len(d) for _, d in data_segments) if data_segments else file_size

            # 烧录前先复位并暂停目标（与 pyocd flash CLI 的 pre_reset 行为一致）
            # 原因：目标可能正在运行用户代码，Flash 控制器状态未知，直接编程会失败
            session.target.reset_and_halt()

            # 第一阶段：擦除（chip erase 可能耗时较长，在前端展示 Erasing... 状态）
            event_manager.emit("flash.progress", {
                "phase": "erase", "current": 0, "total": actual_data_size, "percent": 0,
            })

            def progress_callback(percent: float):
                # FlashLoader 报告的是 0.0-1.0 的浮点数，前端需要 0-100 的百分比
                if self._check_cancel():
                    raise FlashOperationCancelled()
                progress_pct = round(percent * 100, 2)
                # current/total 统一用实际写入量 actual_data_size，与 erase 相位口径一致，
                # 避免 HEX/ELF 下 file_size 与实际数据段大小不符导致前后相位进度不一致。
                event_manager.emit("flash.progress", {
                    "phase": "program",
                    "current": int(actual_data_size * percent),
                    "total": actual_data_size,
                    "percent": progress_pct,
                })

            # 默认 chip_erase="sector" 只擦需要编程的扇区：
            # chip_erase="auto" 在已擦除的 Flash 上会跳过擦除导致编程静默失败，
            # chip_erase="chip" 全片擦除太慢（1 MB Flash 约 10–15 s），由用户显式选择
            erase_mode = erase if erase in ("chip", "sector", "auto") else "sector"
            programmer = FileProgrammer(session, progress=progress_callback, chip_erase=erase_mode)

            # 阶段计时：pyOCD 的 FlashLoader.commit() 先 Erasing 再 Programming，
            # 0.44 只有百分比进度、没有相位回调，用日志时间戳切分擦除/编程耗时
            phases: dict[str, float] = {}
            loader_logger = logging.getLogger("pyocd.flash.loader")

            class _PhaseTimer(logging.Handler):
                def emit(self, record):
                    message = record.getMessage()
                    now = time.time()
                    if message.startswith("Erasing"):
                        phases["erase_start"] = now
                    elif message.startswith("Programming"):
                        phases.setdefault("erase_start", now)
                        phases["erase_ms"] = int((now - phases["erase_start"]) * 1000)
                        phases["program_start"] = now

            phase_timer = _PhaseTimer(level=logging.INFO)
            loader_logger.addHandler(phase_timer)
            try:
                # 注意：FileProgrammer.program() 不支持 verify 参数（pyOCD 0.44 的 FlashLoader.commit 中 verify 为 TODO）
                # 烧录后如需校验，调用独立的 verify() 方法
                programmer.program(file_path, **kwargs)
            finally:
                loader_logger.removeHandler(phase_timer)

            erase_ms = int(phases.get("erase_ms", 0))
            program_ms = int((time.time() - phases.get("program_start", time.time())) * 1000)

            # 第二阶段完成：发送 program 100% 确保进度条走到终点
            event_manager.emit("flash.progress", {
                "phase": "program", "current": actual_data_size, "total": actual_data_size, "percent": 100,
            })

            duration = int((time.time() - start_time) * 1000)
            speed_kbps = (file_size / 1024) / (duration / 1000) if duration > 0 else 0

            # 烧录后自动校验
            verify_ok = True
            verify_ms = 0
            if verify:
                event_manager.log("info", "Verifying...")
                event_manager.emit("flash.progress", {
                    "phase": "verify", "current": 0, "total": actual_data_size, "percent": 0,
                })
                verify_result = self.verify(probe_uid, file_path, base_address=base_address)
                verify_ok = verify_result.success
                verify_ms = verify_result.duration_ms
                if not verify_ok:
                    event_manager.log("error", f"Verify failed: {verify_result.error}")
                    return FlashResult(
                        success=False,
                        error=f"Verify failed: {verify_result.error}",
                        bytes_written=actual_data_size,
                        duration_ms=duration + verify_result.duration_ms,
                    )

            if reset:
                event_manager.log("info", "Reset and run")
                session.target.reset()

            event_manager.log("info", f"Done in {duration}ms ({speed_kbps:.1f} KB/s)")

            return FlashResult(
                success=True,
                bytes_written=actual_data_size,
                duration_ms=duration,
                erase_ms=erase_ms,
                program_ms=program_ms,
                verify_ms=verify_ms,
            )
        except FlashOperationCancelled:
            canceled_ms = int((time.time() - start_time) * 1000)
            event_manager.log("warning", f"Programming cancelled ({canceled_ms}ms)")
            return FlashResult(success=False, error="Operation cancelled by user", duration_ms=canceled_ms)
        except Exception as e:
            logger.exception("Programming failed")
            failed_ms = int((time.time() - start_time) * 1000)
            detail = os.path.basename(file_path) if file_path else "内存数据"
            error_text = self._flash_error("烧录", e, failed_ms, detail, probe_uid=probe_uid)
            event_manager.log("error", error_text)
            return FlashResult(
                success=False,
                error=error_text,
                duration_ms=failed_ms,
            )
        finally:
            # 清理临时文件
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except Exception:
                    pass

    def verify(self, probe_uid: str, file_path: str, data: str = "", base_address: int | None = None,
               reset_target: bool = True) -> FlashResult:
        """校验 Flash 内容：读取 Flash 并与文件/数据逐字节对比

        Args:
            file_path: 固件文件路径（与 data 二选一）
            data: base64 编码的固件数据（与 file_path 二选一）
            base_address: 数据的基地址（使用 data 时必须提供）
            reset_target: 读取 Flash 前是否先 reset_and_halt。

        读取 Flash 为什么必须先复位：Flash 算法写完后，调试口在芯片复位前可能继续
        读到陈旧内容（实机稳定复现：chip erase → program 内部校验必报
        0x08000000 处不一致，复位后读即正确）。因此凡是 Flash 地址的校验，默认
        先 reset_and_halt 再读；RAM 地址仍只 halt，避免复位清掉待校验数据。
        """
        self._begin_operation()
        session = self._get_session(probe_uid)
        if not session:
            return FlashResult(success=False, error="Not connected")

        # 如果提供了 base64 数据，构造数据段
        temp_path = None
        segments = []
        if data:
            import base64 as b64mod
            try:
                raw = b64mod.b64decode(data)
                addr = base_address if base_address is not None else (session.target.memory_map.get_boot_memory().start if session.target.memory_map.get_boot_memory() else 0)
                segments = [(addr, raw)]
                event_manager.log("info", f"Verifying {len(raw)} bytes from memory data at 0x{addr:08X}...")
            except Exception as e:
                return FlashResult(success=False, error=f"Failed to decode data: {e}")
        elif not file_path or not os.path.exists(file_path):
            return FlashResult(success=False, error=f"File not found: {file_path}")

        start_time = time.time()
        try:
            if not segments:
                ext = os.path.splitext(file_path)[1].lower()
                event_manager.log("info", f"Verifying {ext} file...")

                # 提取文件中的数据段 [(address, data_bytes), ...]（只读分析，不触碰目标状态）
                segments = self._extract_file_data(session, file_path, ext, base_address)
                if not segments:
                    return FlashResult(success=False, error="No data segments found in file")

            def _is_flash_addr(addr: int) -> bool:
                region = session.target.memory_map.get_region_for_address(addr)
                return bool(region is not None and getattr(region, "is_flash", False))

            # Flash 数据：复位后再读，避免读到陈旧 Flash；RAM 数据只暂停。
            if reset_target and segments and all(_is_flash_addr(a) for a, _ in segments):
                try:
                    session.target.reset_and_halt()
                except Exception as e:
                    event_manager.log("warning",
                                      f"Verify: reset_and_halt 失败，回退到 halt（可能读到旧数据）: {e}")
                    session.target.halt()
            else:
                session.target.halt()

            total_bytes = sum(len(d) for _, d in segments)
            verified_bytes = 0
            event_manager.emit("flash.progress", {
                "phase": "verify", "current": 0, "total": total_bytes, "percent": 0,
            })

            # 32KB 分块读取（v2 WinUSB 单次事务上限 ~8192 words = 32KB）
            # 4字节对齐时用 block32（比 block8 快 2-3 倍），非对齐回退 block8
            chunk_size = 32768

            def _read_chunk(chunk_addr: int, length: int) -> bytes:
                if chunk_addr % 4 == 0 and length % 4 == 0:
                    words = session.target.read_memory_block32(chunk_addr, length // 4)
                    return array.array('I', words).tobytes()
                return bytes(session.target.read_memory_block8(chunk_addr, length))

            for seg_addr, seg_data in segments:
                for offset in range(0, len(seg_data), chunk_size):
                    if self._check_cancel():
                        raise FlashOperationCancelled()
                    read_len = min(chunk_size, len(seg_data) - offset)
                    addr = seg_addr + offset

                    flash_data = _read_chunk(addr, read_len)
                    file_chunk = seg_data[offset:offset + read_len]

                    if flash_data != file_chunk:
                        # 刚烧录/擦除后立即读，偶尔会拿到尚未完全落盘的旧数据。
                        # 复读一次再判定，避免把成功烧录误报成校验失败
                        # （实机：chip erase 后首次 program 的内部 verify 曾误报）。
                        time.sleep(0.05)
                        retry_data = _read_chunk(addr, read_len)
                        if retry_data == file_chunk:
                            event_manager.log(
                                "warning",
                                f"Verify: transient read mismatch at 0x{addr:08X}, re-read OK")
                            flash_data = retry_data
                        else:
                            flash_data = retry_data
                            # 找到第一个不匹配的字节
                            for i in range(read_len):
                                if flash_data[i] != file_chunk[i]:
                                    mismatch_addr = addr + i
                                    event_manager.log("error",
                                        f"Verify failed at 0x{mismatch_addr:08X}: "
                                        f"expected 0x{file_chunk[i]:02X}, got 0x{flash_data[i]:02X}")
                                    break
                            return FlashResult(
                                success=False,
                                error=f"Verification failed at 0x{mismatch_addr:08X}",
                                duration_ms=int((time.time() - start_time) * 1000),
                            )

                    verified_bytes += read_len
                    event_manager.emit("flash.progress", {
                        "phase": "verify",
                        "current": verified_bytes,
                        "total": total_bytes,
                        "percent": round(verified_bytes / total_bytes * 100, 2),
                    })

            event_manager.emit("flash.progress", {
                "phase": "verify", "current": total_bytes, "total": total_bytes, "percent": 100,
            })
            duration = int((time.time() - start_time) * 1000)
            event_manager.log("info", f"Verify OK ({total_bytes} bytes, {duration}ms)")
            return FlashResult(success=True, duration_ms=duration, bytes_verified=total_bytes)
        except FlashOperationCancelled:
            return FlashResult(success=False, error="Operation cancelled by user")
        except Exception as e:
            logger.exception("Verify failed")
            failed_ms = int((time.time() - start_time) * 1000)
            detail = os.path.basename(file_path) if file_path else "内存数据"
            error_text = self._flash_error("校验", e, failed_ms, detail, probe_uid=probe_uid)
            event_manager.log("error", error_text)
            return FlashResult(success=False, error=error_text, duration_ms=failed_ms)

    def compare(self, probe_uid: str, file_path: str,
                base_address: int | None = None,
                max_diffs: int = 20,
                fail_fast: bool = False) -> dict:
        """对比目标内存/Flash 与固件文件，返回差异列表（不写目标）。

        读取/复位策略与 ``verify`` 保持一致：Flash 地址先 reset_and_halt 再读，
        RAM 地址只 halt。``max_diffs`` 只限制返回的差异条数，默认仍扫描完整范围
        以给出准确总数；``fail_fast=True`` 才在首个差异处停止。
        """
        self._begin_operation()
        session = self._get_session(probe_uid)
        if not session:
            return {"success": False, "error": "Not connected"}

        if not file_path or not os.path.isfile(file_path):
            return {"success": False, "error": f"File not found: {file_path}"}

        max_diffs = max(0, min(int(max_diffs or 0), 1000))
        start_time = time.time()
        try:
            ext = os.path.splitext(file_path)[1].lower()
            segments = self._extract_file_data(session, file_path, ext, base_address)
            if not segments:
                return {"success": False, "error": "No data segments found in file"}

            def _is_flash_addr(addr: int) -> bool:
                region = session.target.memory_map.get_region_for_address(addr)
                return bool(region is not None and getattr(region, "is_flash", False))

            if segments and all(_is_flash_addr(a) for a, _ in segments):
                try:
                    session.target.reset_and_halt()
                except Exception as e:
                    event_manager.log("warning",
                                      f"Compare: reset_and_halt 失败，回退到 halt: {e}")
                    session.target.halt()
            else:
                session.target.halt()

            total_bytes = sum(len(d) for _, d in segments)
            compared = 0
            mismatch_count = 0
            first_mismatch = None
            diffs: list[dict] = []
            stopped = False
            chunk_size = 32768

            def _read_chunk(chunk_addr: int, length: int) -> bytes:
                if chunk_addr % 4 == 0 and length % 4 == 0:
                    words = session.target.read_memory_block32(chunk_addr, length // 4)
                    return array.array('I', words).tobytes()
                return bytes(session.target.read_memory_block8(chunk_addr, length))

            event_manager.emit("flash.progress", {
                "phase": "compare", "current": 0, "total": total_bytes, "percent": 0,
            })

            for seg_addr, seg_data in segments:
                for offset in range(0, len(seg_data), chunk_size):
                    if self._check_cancel():
                        raise FlashOperationCancelled()
                    read_len = min(chunk_size, len(seg_data) - offset)
                    addr = seg_addr + offset
                    actual = _read_chunk(addr, read_len)
                    expected = seg_data[offset:offset + read_len]
                    if actual != expected:
                        # 读 Flash 偶发瞬时旧数据：复读一次再判定
                        time.sleep(0.05)
                        retry = _read_chunk(addr, read_len)
                        if retry == expected:
                            actual = retry
                        else:
                            actual = retry
                            for i in range(read_len):
                                if actual[i] == expected[i]:
                                    continue
                                mismatch_count += 1
                                mismatch_addr = addr + i
                                if first_mismatch is None:
                                    first_mismatch = mismatch_addr
                                if len(diffs) < max_diffs:
                                    diffs.append({
                                        "address": mismatch_addr,
                                        "expected": expected[i],
                                        "actual": actual[i],
                                    })
                                if fail_fast:
                                    stopped = True
                                    break
                    compared += read_len
                    if stopped:
                        break
                    event_manager.emit("flash.progress", {
                        "phase": "compare", "current": compared,
                        "total": total_bytes,
                        "percent": round(compared / total_bytes * 100, 2) if total_bytes else 100,
                    })
                if stopped:
                    break

            duration = int((time.time() - start_time) * 1000)
            event_manager.emit("flash.progress", {
                "phase": "compare", "current": compared, "total": total_bytes,
                "percent": 100 if compared >= total_bytes else round(
                    compared / total_bytes * 100, 2) if total_bytes else 100,
            })
            equal = mismatch_count == 0 and compared >= total_bytes
            if equal:
                event_manager.log("info", f"Compare OK ({compared} bytes, {duration}ms)")
            else:
                event_manager.log(
                    "warning",
                    f"Compare found {mismatch_count} mismatch(es), first at "
                    f"0x{first_mismatch:08X}" if first_mismatch is not None else
                    "Compare found mismatch(es)")
            return {
                "success": True,
                "equal": equal,
                "compared_bytes": compared,
                "total_bytes": total_bytes,
                "mismatch_count": mismatch_count,
                "first_mismatch": first_mismatch,
                "diffs": diffs,
                "fail_fast": bool(fail_fast),
                "duration_ms": duration,
            }
        except FlashOperationCancelled:
            return {"success": False, "error": "Operation cancelled by user"}
        except Exception as e:
            logger.exception("Compare failed")
            failed_ms = int((time.time() - start_time) * 1000)
            error_text = self._flash_error("对比", e, failed_ms, os.path.basename(file_path), probe_uid=probe_uid)
            event_manager.log("error", error_text)
            return {"success": False, "error": error_text, "duration_ms": failed_ms}

    def _extract_file_data(self, session, file_path: str, ext: str, base_address: int | None = None) -> list[tuple[int, bytes]]:
        """从固件文件中提取数据段，返回 [(address, data_bytes), ...]"""
        if ext == ".bin":
            if base_address is not None:
                base_addr = base_address
            else:
                region = session.target.memory_map.get_boot_memory()
                base_addr = region.start if region else 0
            with open(file_path, 'rb') as f:
                data = f.read()
            return [(base_addr, data)]

        elif ext == ".hex":
            return self._parse_hex_data(file_path)

        elif ext in (".elf", ".axf"):
            return self._parse_elf_data(file_path, session)

        else:
            return []

    def _parse_hex_data(self, file_path: str) -> list[tuple[int, bytes]]:
        """解析 Intel HEX 文件，返回 [(address, data_bytes), ...]"""
        segments = []
        current_addr = 0
        base_addr = 0
        seg_start = None
        seg_data = bytearray()

        with open(file_path, 'r') as f:
            for line in f:
                line = line.strip()
                if not line or not line.startswith(":"):
                    continue

                data_str = line[1:]
                byte_count = int(data_str[0:2], 16)
                address = int(data_str[2:6], 16)
                record_type = int(data_str[6:8], 16)
                data_hex = data_str[8:8 + byte_count * 2]

                if record_type == 0:  # Data record
                    full_addr = base_addr + address
                    if seg_start is None:
                        seg_start = full_addr
                    elif full_addr != seg_start + len(seg_data):
                        # 地址不连续，保存当前段并开始新段
                        segments.append((seg_start, bytes(seg_data)))
                        seg_start = full_addr
                        seg_data = bytearray()
                    seg_data.extend(bytes.fromhex(data_hex))
                elif record_type == 4:  # Extended linear address
                    if seg_start is not None and seg_data:
                        segments.append((seg_start, bytes(seg_data)))
                        seg_start = None
                        seg_data = bytearray()
                    base_addr = int(data_str[8:12], 16) << 16
                elif record_type == 1:  # End of file
                    break

        if seg_start is not None and seg_data:
            segments.append((seg_start, bytes(seg_data)))

        return segments

    def _parse_elf_data(self, file_path: str, session=None) -> list[tuple[int, bytes]]:
        """解析 ELF/AXF 文件，返回 [(address, data_bytes), ...]

        仅提取落在 Flash 内存区域的 section，避免 verify 时比较 RAM 区域（如 .data）导致失败。
        """
        from elftools.elf.elffile import ELFFile

        # 收集所有 Flash 区域的地址范围
        flash_ranges = []
        if session is not None:
            for region in session.target.memory_map:
                # region.type 是 MemoryType 枚举，需取 .value 或用 is_flash 属性
                rtype = region.type
                is_flash = (getattr(rtype, 'value', str(rtype)) == 'flash'
                            or getattr(rtype, 'name', '') == 'FLASH'
                            or getattr(region, 'is_flash', False))
                if is_flash:
                    flash_ranges.append((region.start, region.start + region.length))

        segments = []
        with open(file_path, 'rb') as f:
            elf = ELFFile(f)
            for section in elf.iter_sections():
                if (section.header.sh_type == 'SHT_PROGBITS'
                        and section.header.sh_size > 0
                        and section.header.sh_flags & 0x2):  # SHF_ALLOC
                    sh_addr = section.header.sh_addr
                    sh_size = section.header.sh_size
                    # 如果有 Flash 区域信息，只保留落在 Flash 中的 section
                    if flash_ranges:
                        in_flash = any(start <= sh_addr < end for start, end in flash_ranges)
                        if not in_flash:
                            continue
                    data = section.data()
                    if data:
                        segments.append((sh_addr, data))
        return segments

    def fill_memory(
        self,
        probe_uid: str,
        address: int,
        size: int,
        value: int = 0xFF,
    ) -> FlashResult:
        """填充内存区域（支持 Flash 和 RAM）

        注意：当前前端 Fill Memory 功能已改为纯前端数据操作（仅在数据 Tab 中填充），
        不再调用此后端方法。此方法保留供未来可能的直接设备填充用途。

        Args:
            address: 起始地址
            size: 填充字节数
            value: 填充字节值 (0-255)
        """
        session = self._get_session(probe_uid)
        if not session:
            return FlashResult(success=False, error="Not connected")

        if size <= 0:
            return FlashResult(success=False, error="Size must be positive")
        if not (0 <= value <= 255):
            return FlashResult(success=False, error="Value must be 0-255")

        self._begin_operation()
        start_time = time.time()
        try:
            data = bytes([value]) * size

            # 判断目标地址是 Flash 还是 RAM
            region = session.target.memory_map.get_region_for_address(address)
            if region and region.is_flash:
                # Flash：使用 FlashLoader（自动处理擦除+编程）
                from pyocd.flash.loader import FlashLoader
                event_manager.log("info", f"Filling flash 0x{address:08X}..0x{address + size - 1:08X} with 0x{value:02X}")

                # 填充范围必须落在单个 region 内；跨 region/越界交给 loader 会报
                # 不直观的 ValueError，这里提前给出可执行的错误。
                if not region.contains_range(start=address, end=address + size - 1):
                    return FlashResult(
                        success=False,
                        error=(f"填充范围 0x{address:08X}..0x{address + size - 1:08X} "
                               f"超出 Flash region 0x{region.start:08X}..0x{region.start + region.length - 1:08X}，"
                               "请缩小范围或分批填充。"),
                    )

                # 填充前先复位并暂停目标（与 program 函数的 pre_reset 行为一致）
                # 原因：目标可能正在运行用户代码，Flash 控制器状态未知，直接编程会失败
                session.target.reset_and_halt()

                # 分块处理（避免大块内存占用）
                # 注意：FlashLoader 需要传入 session（提供 .board/.options），传入 session.target
                # 会因缺少 .board/.options 属性导致 AttributeError（参照 program 函数 FileProgrammer(session, ...) 用法）
                CHUNK_SIZE = 0x10000  # 64KB
                # chip_erase="sector"：与 program 一致，避免 auto 在已擦除 Flash 上跳过擦除
                loader = FlashLoader(session, chip_erase="sector")
                for offset in range(0, size, CHUNK_SIZE):
                    chunk = data[offset:offset + CHUNK_SIZE]
                    loader.add_data(address + offset, chunk)
                    event_manager.emit("flash.progress", {
                        "phase": "fill",
                        "current": offset + len(chunk),
                        "total": size,
                        "percent": round((offset + len(chunk)) / size * 100, 2),
                    })
                loader.commit()

                # 与 erase/program 一致：结束后复位一次，保证后续读取/校验拿到真实内容
                try:
                    session.target.reset_and_halt()
                except Exception as e:
                    event_manager.log("warning", f"Fill: 填充后复位失败（后续读取可能不准确）: {e}")
            else:
                # RAM：直接写入
                event_manager.log("info", f"Filling RAM 0x{address:08X}..0x{address + size - 1:08X} with 0x{value:02X}")
                CHUNK_SIZE = 0x10000  # 64KB
                for offset in range(0, size, CHUNK_SIZE):
                    chunk = data[offset:offset + CHUNK_SIZE]
                    session.target.write_memory_block8(address + offset, chunk)
                    event_manager.emit("flash.progress", {
                        "phase": "fill",
                        "current": offset + len(chunk),
                        "total": size,
                        "percent": round((offset + len(chunk)) / size * 100, 2),
                    })

            duration = int((time.time() - start_time) * 1000)
            event_manager.log("info", f"Fill done in {duration}ms ({size / 1024:.1f} KB)")
            return FlashResult(success=True, bytes_written=size, duration_ms=duration)
        except Exception as e:
            logger.exception("Fill memory failed")
            failed_ms = int((time.time() - start_time) * 1000)
            error_text = self._flash_error("填充", e, failed_ms, probe_uid=probe_uid)
            event_manager.log("error", error_text)
            return FlashResult(success=False, error=error_text, duration_ms=failed_ms)

    def check_blank(
        self,
        probe_uid: str,
        address: int | None = None,
        size: int | None = None,
    ) -> dict:
        """检查 Flash 是否为空白（全 0xFF）

        优化策略（对标 STM32CubeProgrammer <10s 方案）：
        1. 提升 SWD 频率至 ST-LINK 支持的最高值（4.6MHz V2 / 9MHz V3）
        2. 使用 read_memory_block32 批量读取（比 block8 快 2-3 倍），4字节对齐时自动启用
        3. 大块读取（32KB = 8192 words），仅每 5% 发送一次进度事件
        4. 空白检查用 data.count(0xFF) == len(data)（C 级，O(n) 但常数极小）
        5. 提前终止：找到首个非 0xFF 字节即停止扫描（非空场景下节省绝大部分读取时间）

        Args:
            address: 起始地址，None 则从 flash 起始
            size: 检查大小，None 则检查整个 flash
        Returns:
            dict: success, is_blank, blank_bytes, total_bytes, scanned_bytes,
                  first_nonblank_addr, early_terminated, duration_ms
        """
        self._begin_operation()
        session = self._get_session(probe_uid)
        if not session:
            return {"success": False, "error": "Not connected"}

        start_time = time.time()
        try:
            from pyocd.core.memory_map import MemoryType

            flash_regions = [r for r in session.target.memory_map if r.type == MemoryType.FLASH]
            if not flash_regions:
                return {"success": False, "error": "No flash memory found"}

            # 确定检查范围
            if address is not None and size is not None:
                regions_to_check = []
                for r in flash_regions:
                    if r.start + r.length > address and r.start < address + size:
                        regions_to_check.append(r)
            else:
                regions_to_check = flash_regions

            # reset_and_halt 确保目标处于已知状态，避免用户代码干扰 Flash 读取
            session.target.reset_and_halt()

            total_bytes = 0
            scanned_bytes = 0
            blank_bytes = 0
            first_nonblank_addr = None
            early_terminated = False
            chunk_words = 8192  # 8192 words = 32KB per chunk — block32 最优批量大小

            # 计算总大小用于进度
            check_total = 0
            for region in regions_to_check:
                if address is not None and size is not None:
                    start = max(region.start, address)
                    end = min(region.start + region.length, address + size)
                    check_total += max(0, end - start)
                else:
                    check_total += region.length

            event_manager.log("info", f"Check blank: {check_total} bytes, {len(regions_to_check)} region(s)")
            event_manager.emit("flash.progress", {
                "phase": "blank", "current": 0, "total": check_total, "percent": 0,
            })

            last_progress_pct = -1

            for region in regions_to_check:
                # 注意用 is not None：G32F037 等 Pack 的 Flash 起始地址就是 0x0，
                # 用真值判断会把 --addr 0x0 误当成“未指定范围”，从而扫描整个 region。
                start = max(region.start, address) if address is not None else region.start
                end = (
                    min(region.start + region.length, address + size)
                    if (address is not None and size is not None)
                    else region.start + region.length
                )
                region_total = end - start

                offset = 0
                while offset < region_total:
                    if self._check_cancel():
                        event_manager.emit("flash.progress", {
                            "phase": "blank", "current": total_bytes, "total": check_total, "percent": 100,
                        })
                        event_manager.log("warning", f"Check blank cancelled at {total_bytes} bytes")
                        return {"success": False, "error": "Cancelled", "duration_ms": int((time.time() - start_time) * 1000)}

                    # block32 读取（比 block8 快 2-3 倍），非对齐地址/长度回退 block8
                    read_bytes = min(chunk_words * 4, region_total - offset)
                    addr = start + offset
                    if addr % 4 == 0 and read_bytes % 4 == 0:
                        words = session.target.read_memory_block32(addr, read_bytes // 4)
                        data = array.array('I', words).tobytes()
                    else:
                        data = session.target.read_memory_block8(addr, read_bytes)

                    # C 级操作：count(0xFF) 是 bytearray 的内置 C 方法，极快
                    ff_count = data.count(0xFF)

                    if ff_count == len(data):
                        # 整块全 0xFF — 最快路径，无需 Python 循环
                        blank_bytes += len(data)
                    else:
                        # 有非 0xFF 字节 — 需要找到位置
                        blank_bytes += ff_count
                        if first_nonblank_addr is None:
                            # Python 循环仅在非空白块中执行（罕见路径）
                            for i in range(len(data)):
                                if data[i] != 0xFF:
                                    first_nonblank_addr = start + offset + i
                                    break
                            # 提前终止：已找到首个非空地址，无需继续扫描剩余 Flash
                            # 非空场景下可节省绝大部分 SWD 读取时间
                            early_terminated = True
                            total_bytes += read_bytes
                            scanned_bytes = total_bytes
                            break

                    total_bytes += read_bytes
                    scanned_bytes = total_bytes
                    offset += read_bytes

                    # 减少进度事件频率：仅在百分比变化 >= 5% 时发送
                    pct = round(total_bytes / check_total * 100, 2) if check_total > 0 else 100
                    if pct >= last_progress_pct + 5 or pct >= 100:
                        last_progress_pct = pct
                        event_manager.emit("flash.progress", {
                            "phase": "blank",
                            "current": total_bytes,
                            "total": check_total,
                            "percent": pct,
                        })

                # 提前终止时跳出外层 region 循环，不再扫描剩余 region
                if early_terminated:
                    break

            is_blank = (first_nonblank_addr is None)
            duration = int((time.time() - start_time) * 1000)
            event_manager.emit("flash.progress", {
                "phase": "blank", "current": total_bytes, "total": total_bytes, "percent": 100,
            })

            if is_blank:
                event_manager.log("info", f"Check blank: PASSED ({total_bytes} bytes all 0xFF, {duration}ms)")
            else:
                pct_scanned = round(scanned_bytes / check_total * 100, 1) if check_total > 0 else 100
                event_manager.log("info", f"Check blank: FAILED (first non-blank at 0x{first_nonblank_addr:08X}, scanned {scanned_bytes}/{check_total} bytes ({pct_scanned}%), {duration}ms)")

            return {
                "success": True,
                "is_blank": is_blank,
                "blank_bytes": blank_bytes,
                "total_bytes": total_bytes,
                "scanned_bytes": scanned_bytes,
                "first_nonblank_addr": first_nonblank_addr,
                "early_terminated": early_terminated,
                "duration_ms": duration,
            }
        except Exception as e:
            logger.exception("Check blank failed")
            event_manager.log("error", f"Check blank failed: {e}")
            return {"success": False, "error": str(e), "duration_ms": int((time.time() - start_time) * 1000)}

    def read_back(
        self,
        probe_uid: str,
        read_type: str = "chip",
        address: int = 0,
        size: int = 0,
        output_path: str = "",
    ) -> dict:
        """读取 Flash 内容，返回 base64 编码数据

        使用 read_memory_block32 批量读取（4字节对齐），比 block8 快 2-3 倍。
        Flash 起始地址和大小总是 4 字节对齐，可安全使用 block32。

        Args:
            read_type: "chip" 遍历所有 flash region，"range"/"sectors" 读取指定范围
            address: 起始地址（range/sectors 模式）
            size: 读取大小（range/sectors 模式）
            output_path: 可选，如果提供则同时保存到文件
        Returns:
            dict: success, base64_data, base_address, bytes_read, duration_ms
        """
        self._begin_operation()
        session = self._get_session(probe_uid)
        if not session:
            return {"success": False, "error": "Not connected"}

        start_time = time.time()
        try:
            import base64
            import struct
            from pyocd.core.memory_map import MemoryType

            flash_regions = [r for r in session.target.memory_map if r.type == MemoryType.FLASH]
            if not flash_regions:
                return {"success": False, "error": "No flash memory found"}

            # reset_and_halt 确保目标处于已知状态，避免用户代码干扰 Flash 读取
            session.target.reset_and_halt()

            # chunk_words: 每次 read_memory_block32 调用的 word 数
            # v2 (WinUSB 512B packet, 64 packets): 单次事务最多 ~8000 words，用 8192 接近上限
            # v1 (HID 64B packet, 4 packets): 单次事务最多 ~60 words，但 pyOCD 内部会自动分包
            chunk_words = 8192  # 8192 words = 32KB per chunk
            total_read = 0
            all_data = bytearray()

            def read_block32(addr: int, byte_len: int) -> bytes:
                """用 block32 读取，返回 bytes。byte_len 自动向下对齐到 4 字节。"""
                word_count = byte_len // 4
                if word_count == 0:
                    return b''
                words = session.target.read_memory_block32(addr, word_count)
                # 用 array 批量转换，比 struct.pack 快 3-5 倍（避免 Python 函数调用开销）
                import array
                arr = array.array('I', words)
                return arr.tobytes()

            if read_type == "chip":
                # 遍历所有 flash region
                base_addr = flash_regions[0].start
                total_size = sum(r.length for r in flash_regions)

                event_manager.log("info", f"Read back entire chip: {total_size} bytes, {len(flash_regions)} region(s)")
                event_manager.emit("flash.progress", {
                    "phase": "read", "current": 0, "total": total_size, "percent": 0,
                })

                for region in flash_regions:
                    offset = 0
                    while offset < region.length:
                        if self._check_cancel():
                            event_manager.emit("flash.progress", {
                                "phase": "read", "current": total_read, "total": total_size, "percent": 100,
                            })
                            event_manager.log("warning", f"Read back cancelled at {total_read} bytes")
                            return {"success": False, "error": "Cancelled", "duration_ms": int((time.time() - start_time) * 1000)}

                        read_bytes = min(chunk_words * 4, region.length - offset)
                        data = read_block32(region.start + offset, read_bytes)
                        all_data.extend(data)
                        total_read += len(data)
                        offset += read_bytes
                        event_manager.emit("flash.progress", {
                            "phase": "read",
                            "current": total_read,
                            "total": total_size,
                            "percent": round(total_read / total_size * 100, 2),
                        })
            else:
                # range / sectors 模式：从 address 读取 size 字节
                base_addr = address
                total_size = size

                event_manager.log("info", f"Read back range: 0x{address:08X} ~ 0x{address + size:08X} ({size} bytes)")
                event_manager.emit("flash.progress", {
                    "phase": "read", "current": 0, "total": total_size, "percent": 0,
                })

                offset = 0
                while offset < size:
                    if self._check_cancel():
                        event_manager.emit("flash.progress", {
                            "phase": "read", "current": total_read, "total": total_size, "percent": 100,
                        })
                        event_manager.log("warning", f"Read back cancelled at {total_read} bytes")
                        return {"success": False, "error": "Cancelled", "duration_ms": int((time.time() - start_time) * 1000)}

                    read_bytes = min(chunk_words * 4, size - offset)
                    data = read_block32(address + offset, read_bytes)
                    all_data.extend(data)
                    total_read += len(data)
                    offset += read_bytes
                    event_manager.emit("flash.progress", {
                        "phase": "read",
                        "current": total_read,
                        "total": total_size,
                        "percent": round(total_read / total_size * 100, 2),
                    })

            event_manager.emit("flash.progress", {
                "phase": "read", "current": total_read, "total": total_read, "percent": 100,
            })

            # 可选：同时保存到文件
            if output_path:
                with open(output_path, "wb") as f:
                    f.write(bytes(all_data))

            duration = int((time.time() - start_time) * 1000)
            speed_kbps = (total_read / 1024) / (duration / 1000) if duration > 0 else 0
            event_manager.log("info", f"Read back {total_read} bytes from 0x{base_addr:08X} ({duration}ms, {speed_kbps:.1f} KB/s)")
            return {
                "success": True,
                "base64_data": base64.b64encode(bytes(all_data)).decode("ascii"),
                "base_address": base_addr,
                "bytes_read": total_read,
                "duration_ms": duration,
            }
        except Exception as e:
            logger.exception("Read back failed")
            event_manager.log("error", f"Read back failed: {e}")
            return {"success": False, "error": str(e), "duration_ms": int((time.time() - start_time) * 1000)}

    def reset(self, probe_uid: str, reset_type: str = "hw", run: bool = True) -> bool:
        """复位目标"""
        session = self._get_session(probe_uid)
        if not session:
            return False

        try:
            event_manager.log("info", f"Reset ({reset_type}, {'run' if run else 'halt'})")
            if reset_type == "hw":
                session.probe.reset()
            else:
                session.target.reset()

            if run:
                session.target.resume()
            else:
                # reset() / probe.reset() 后目标可能自动运行；--no-run 需保持 halt
                session.target.halt()

            event_manager.log("info", f"Reset done")
            # 广播设备复位：RTT/Monitor 等订阅者立即作废旧会话（代际号 +1），
            # 不再依赖轮询 DHCSR 去"发现"复位。
            probe_registry.reset(probe_uid, "debug")
            return True
        except Exception as e:
            event_manager.log("error", f"Reset failed: {e}")
            return False

    def read_memory(self, probe_uid: str, address: int, size: int) -> bytes:
        """读取内存（自动 halt，通过内存缓存层）"""
        session = self._get_session(probe_uid)
        if not session:
            raise RuntimeError("Not connected")

        session.target.halt()
        return bytes(session.target.read_memory_block8(address, size))

    def get_op_lock(self, probe_uid: str) -> threading.Lock:
        """获取该探针的调试/刷新协调锁（per-UID，挂在 ProbeContext 上）。

        用户调试操作（halt/step/continue/reset 等，经 commander_backend）持有该锁
        （阻塞获取）；周期刷新（read_memory_direct / 外设寄存器读取）try-acquire，
        获取不到直接跳过，保证调试操作不被周期性刷新并发访问 pyOCD target 影响。

        锁实例由 probe_registry 统一持有：连接/断开不再另建一份锁，避免"同一个
        探针两把锁"导致互斥失效（断开清理与残留操作并发时尤易触发）。
        上下文已清理（断开后残留的轮询线程）时返回一次性锁，避免把已删除的
        探针条目重新创建出来。
        """
        ctx = probe_registry.get(probe_uid)
        return ctx.op_lock if ctx is not None else threading.Lock()

    def read_memory_direct(self, probe_uid: str, address: int, size: int) -> Optional[bytes]:
        """直接读取内存（不 halt、不经过缓存层），仅适用于目标已暂停场景。

        与 read_memory 的区别：
          - 不调用 session.target.halt()：避免在已暂停目标上产生不必要的状态变更
          - 通过 core 的 AP 直接读取，绕过 MemoryCache 缓存层，确保返回最新值
          - try-acquire 协调锁：用户调试操作（halt/step/continue/reset）执行期间
            返回 None，调用方跳过本轮刷新，避免与调试操作并发访问 pyOCD target
        """
        lock = self.get_op_lock(probe_uid)
        if not lock.acquire(blocking=False):
            return None
        try:
            session = self._get_session(probe_uid)
            if not session:
                raise RuntimeError("Not connected")
            core = session.target.selected_core_or_raise
            return bytes(core.read_memory_block8(address, size))
        finally:
            lock.release()

    def write_memory_direct(self, probe_uid: str, address: int, data: bytes) -> None:
        """直接写内存（不 halt、不经过缓存层），仅适用于目标已暂停场景。

        与 read_memory_direct 对称：通过 core 的 AP 直接写入，绕过 MemoryCache 缓存层，
        避免写入后缓存仍返回旧值导致回显不一致。
        """
        session = self._get_session(probe_uid)
        if not session:
            raise RuntimeError("Not connected")
        core = session.target.selected_core_or_raise
        core.write_memory_block8(address, data)

    def write_core_register(self, probe_uid: str, name: str, value: int) -> None:
        """写核心寄存器（仅目标暂停时有效）。"""
        session = self._get_session(probe_uid)
        if not session:
            raise RuntimeError("Not connected")
        core = session.target.selected_core_or_raise
        core.write_core_register(name.lower(), value)

    # ── 清理 ──────────────────────────────────────────────

    def cleanup(self, wait: bool = True, timeout: float = 8.0):
        """关闭所有会话。

        wait=True 时等待每个会话的后台关闭完成，确保进程退出前探针（如 J-Link）
        句柄已释放——否则后台关闭线程可能还没执行就随进程一起结束，导致 J-Link
        残留在系统中。
        """
        with self._lock:
            uids = list(self._sessions.keys())

        for uid in uids:
            self.disconnect(uid, wait=wait, timeout=timeout)


# 全局单例
backend = PyOCDBackend()
