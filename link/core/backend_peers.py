"""其他 OMNI link 后端进程的发现与探针占用接管。

## 背景

同一台机器上可能同时存在多个 link 后端：GUI（Electron）总是拉起自己的后端，
而 ``omni`` CLI 在找不到可复用后端时也会拉起一个。两个后端各自持有 pyOCD /
J-Link 句柄去 open 同一支探针时，后到者会得到底层报错（J-Link 是
``J-Link is already open.``，CMSIS-DAP 是设备被独占），此后反复重试也无法恢复。

## 发现策略

登记表 ``backend.json`` 只记录**最后启动**的后端，无法覆盖"先起 CLI、后起 GUI"
的情况，因此这里同时做两件事：

1. 读登记表（确定是 link 后端，health 失败时按"僵死后端"处理）；
2. 用 psutil 扫描本机 LISTEN 端口，只保留进程名像 python/omni 的候选，
   再用 ``/api/health`` 校验 ``service == "link"`` 且 ``pid != 自身``。

## 动作

- 对端**空闲**：``POST /api/probes/{uid}/disconnect?wait=true`` 让它主动释放；
- 对端**正在操作**：由 API 层返回结构化错误，前端确认后才调用本模块断开；
- 对端**僵死**（登记表指向的进程还在，但 health 超时）：确认后终止进程树。

跨进程的外部工具（Keil / Ozone / J-Link）无法通过这种方式安全抢占，
本模块不做任何处理，由调用方给出明确提示。
"""

import json
import logging
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# health / states 的短超时：对端卡死时不能让当前连接请求跟着一起等
HEALTH_TIMEOUT = 0.8
STATES_TIMEOUT = 1.2
# 让对端"断开并等待句柄真正释放"的 HTTP 超时（对端内部最多等 8s）
DISCONNECT_TIMEOUT = 15.0

# 进程名里出现这些片段才认为是潜在的后端进程（避免把无关本地服务当探针占用者）
_PROCESS_HINTS = ("python", "omni", "pyocd")


@dataclass
class Peer:
    """一个对其他 link 后端的发现结果。"""

    pid: int
    port: int
    version: str = ""
    #: 是否来自登记表（可以确定它就是 link 后端）
    known: bool = False
    #: health 是否响应（False 表示进程还在但后端已僵死）
    responsive: bool = True


@dataclass
class ProbeOwner:
    """当前占用指定探针的对端后端。"""

    peer: Peer
    #: 对端是否正在执行硬件操作（flash / RTT / commander 等）
    busy: bool = False
    #: 忙的原因（展示给用户）
    activity: str | None = None


def _registry_data() -> dict | None:
    """读取 link 服务登记表（路径与 common.omni_service 保持一致）。"""
    try:
        from common import omni_service

        path = omni_service.registry_path("link")
    except Exception:  # noqa: BLE001 - 独立运行（测试/脚本）时退回默认目录
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        path = os.path.join(base, "omni-link", "backend.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001
        if os.name == "nt":
            # Windows 上 os.kill(pid, 0) 会直接结束进程，不能用；退回 tasklist 代价太高，
            # 没有 psutil 时按"存活"处理，交给 health 超时判定。
            return True
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def _psutil_listeners() -> list[tuple[int, int]]:
    """返回 (pid, port)：本机 LISTEN 且进程名像 python/omni 的端口。"""
    try:
        import psutil
    except Exception:  # noqa: BLE001 - 没有 psutil 时只用登记表
        return []

    try:
        conns = psutil.net_connections(kind="inet")
    except Exception:  # noqa: BLE001
        return []

    result: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    for conn in conns:
        try:
            if conn.status != psutil.CONN_LISTEN or not conn.laddr or not conn.pid:
                continue
            ip = conn.laddr.ip
            if ip not in ("127.0.0.1", "0.0.0.0", "::1", "::"):
                continue
            name = (psutil.Process(conn.pid).name() or "").lower()
            if not any(hint in name for hint in _PROCESS_HINTS):
                continue
            item = (int(conn.pid), int(conn.laddr.port))
            if item not in seen:
                seen.add(item)
                result.append(item)
        except Exception:  # noqa: BLE001 - 单个连接无权限/已消失
            continue
    return result


def _candidates() -> dict[int, tuple[bool, int]]:
    """候选端口 -> (是否来自登记表, 登记表记录的 pid)。"""
    candidates: dict[int, tuple[bool, int]] = {}

    reg = _registry_data()
    if reg:
        try:
            port = int(reg.get("port") or 0)
            pid = int(reg.get("pid") or 0)
            if port:
                candidates[port] = (True, pid)
        except (TypeError, ValueError):
            pass

    # 开发模式固定端口（Electron 与 CLI 共用同一份配置时可直接命中，
    # 扫描不到监听者的场景下也能兜底）
    try:
        env_port = int(os.environ.get("OMNI_BACKEND_PORT") or 0)
        if env_port:
            candidates.setdefault(env_port, (False, 0))
    except ValueError:
        pass

    for pid, port in _psutil_listeners():
        if pid == os.getpid():
            continue
        known = candidates.get(port, (False, 0))[0]
        candidates[port] = (known, pid)
    return candidates


def _http_json(port: int, path: str, method: str = "GET", timeout: float = HEALTH_TIMEOUT) -> dict:
    url = f"http://127.0.0.1:{int(port)}{path}"
    data = b"" if method == "POST" else None
    request = urllib.request.Request(url, data=data, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - 仅本机回环
        body = response.read()
    if not body:
        return {}
    parsed = json.loads(body.decode("utf-8"))
    return parsed if isinstance(parsed, dict) else {}


def _check_peer(port: int, known: bool, registry_pid: int) -> Peer | None:
    try:
        health = _http_json(port, "/api/health", timeout=HEALTH_TIMEOUT)
    except Exception:  # noqa: BLE001 - 超时/连接被拒
        if known and _pid_alive(registry_pid):
            # 登记表指向的后端进程还在，但 health 不响应：大概率事件循环被卡死的
            # 硬件调用拖住。标记为 known + 不响应，由调用方在用户确认后终止。
            return Peer(pid=registry_pid, port=port, known=True, responsive=False)
        return None

    if health.get("service") != "link":
        return None
    try:
        pid = int(health.get("pid") or registry_pid or 0)
    except (TypeError, ValueError):
        pid = registry_pid
    if pid == os.getpid():
        return None
    return Peer(
        pid=pid,
        port=int(port),
        version=str(health.get("version") or ""),
        known=known,
        responsive=True,
    )


def discover_peers() -> list[Peer]:
    """发现除自身以外的 link 后端（含僵死后端）。"""
    candidates = _candidates()
    if not candidates:
        return []
    items = [(port, known, pid) for port, (known, pid) in candidates.items()]
    peers: list[Peer] = []
    # health 是短超时，但候选可能有好几个，并行避免串行累加
    with ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
        for peer in pool.map(lambda item: _check_peer(*item), items):
            if peer is not None:
                peers.append(peer)
    return peers


def _get_probe_state(peer: Peer, uid: str) -> dict | None:
    if not peer.responsive:
        return None
    try:
        data = _http_json(peer.port, "/api/probes/states", timeout=STATES_TIMEOUT)
    except Exception:  # noqa: BLE001
        return None
    for item in data.get("probes") or []:
        if str(item.get("uid")) == uid:
            return item
    return None


def find_probe_owner(uid: str) -> ProbeOwner | None:
    """查找当前持有指定探针**连接**的其他后端。

    返回 ``None`` 表示没有发现 OMNI 后端占用（可能是外部工具，或探针确实不在）。
    """
    for peer in discover_peers():
        if not peer.responsive:
            if peer.known:
                return ProbeOwner(
                    peer,
                    busy=False,
                    activity="后端无响应（可能已僵死）",
                )
            continue
        state = _get_probe_state(peer, uid)
        if not state:
            continue
        value = str(state.get("state") or "")
        if value not in ("connected", "connecting"):
            continue
        activity = state.get("activity")
        busy = bool(state.get("busy")) or value == "connecting"
        if value == "connecting" and not activity:
            activity = "正在连接中"
        return ProbeOwner(peer, busy=busy, activity=str(activity) if activity else None)
    return None


def disconnect_probe(peer: Peer, uid: str) -> bool:
    """让对端断开并等待句柄释放。"""
    path = f"/api/probes/{urllib.parse.quote(uid)}/disconnect?wait=true"
    try:
        _http_json(peer.port, path, method="POST", timeout=DISCONNECT_TIMEOUT)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Peer %s:%s disconnect %s failed: %s", peer.pid, peer.port, uid, exc)
        return False


def terminate_peer(peer: Peer) -> bool:
    """终止僵死的对端后端进程树（仅对登记表确认过的 link 后端调用）。"""
    pid = int(peer.pid or 0)
    if pid <= 0 or pid == os.getpid():
        return False

    try:
        import psutil

        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        for child in children:
            try:
                child.terminate()
            except Exception:  # noqa: BLE001
                pass
        proc.terminate()
        _, alive = psutil.wait_procs([proc, *children], timeout=3.0)
        for item in alive:
            try:
                item.kill()
            except Exception:  # noqa: BLE001
                pass
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("psutil 终止后端 pid=%s 失败: %s", pid, exc)

    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("taskkill 终止后端 pid=%s 失败: %s", pid, exc)
            return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 9)
            return True
        except OSError:
            return False
    return False
