"""USB 链路失效分类与状态修正的离线回归测试（无需硬件）。

对应实机问题（2026-12-16）：探针断链后 pyusb 报 ``[Errno 5] Input/Output Error``，
但 pyOCD 的 session 仍然 ``is_open``，于是 ``probe list`` 一直显示 connected、
每条读写命令都重复报同一个 I/O 错误；只有重启后端或重新插拔才能恢复。

覆盖：

1. ``is_link_fault`` 能识别断链（含中文 locale 的 ``OSError``、pyusb 文案），
   且不把普通参数/算法错误误判成链路问题；
2. ``mark_link_fault`` 把会话标成 ERROR 并写入可执行的恢复提示，重复调用幂等；
3. ``_flash_error`` 把链路失效包装成带恢复命令的错误文本。

用法::

    cd link
    python tests/test_link_fault.py
"""

import os
import sys

LINK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, LINK_DIR)

from core.pyocd_backend import (  # noqa: E402
    ProbeSession, ProbeState, PyOCDBackend, is_link_fault, link_fault_hint,
)

failures: list[str] = []


def check(name: str, cond: bool, detail: str = ""):
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name}" + (f"  ({detail})" if detail else ""))
        failures.append(name)


def test_is_link_fault():
    print("[1] 断链识别")
    check("pyusb 文案（Errno 5）", is_link_fault(OSError(5, "Input/Output Error")))
    check("中文 locale 的 OSError(5)", is_link_fault(OSError(5, "输入/输出错误")))
    check("USBError 文案", is_link_fault(RuntimeError("USBError: [Errno None] libusb_error_no_device")))
    check("设备消失", is_link_fault(OSError("No such device")))
    check("参数错误不算", not is_link_fault(ValueError("length (2) is not aligned to width (4)")))
    check("算法错误不算", not is_link_fault(RuntimeError("Unspecified error.")))
    check("提示里带 force 重连命令", "--force" in link_fault_hint("852001270"))


def test_mark_link_fault():
    print("[2] 会话状态修正")
    backend = PyOCDBackend()
    session = ProbeSession(uid="uid1", state=ProbeState.CONNECTED)
    backend._sessions["uid1"] = session

    changed = backend.mark_link_fault("uid1", OSError(5, "Input/Output Error"))
    check("首次标记生效", changed is True)
    check("状态变为 ERROR", backend.get_state("uid1") == ProbeState.ERROR,
          backend.get_state("uid1").value)
    error = backend.get_session_error("uid1") or ""
    check("错误原因含原始信息", "Input/Output Error" in error, error)
    check("错误原因含恢复命令", "--force" in error, error)
    check("重复标记幂等", backend.mark_link_fault("uid1", OSError(5, "x")) is False)
    check("未知探针不改状态", backend.mark_link_fault("nope", OSError(5, "x")) is False)


def test_flash_error_text():
    print("[3] Flash 错误文本")
    backend = PyOCDBackend()
    backend._sessions["uid2"] = ProbeSession(uid="uid2", state=ProbeState.CONNECTED)
    text = backend._flash_error("烧录", OSError(5, "Input/Output Error"), 120,
                                "app.hex", probe_uid="uid2")
    check("含阶段与耗时", "烧录失败" in text and "120ms" in text, text)
    check("含恢复提示", "--force" in text, text)
    check("顺带标记会话", backend.get_state("uid2") == ProbeState.ERROR)

    text2 = backend._flash_error("擦除", RuntimeError("Unspecified error."), 10,
                                 probe_uid="uid2")
    check("原有 unspecified 提示保留", "目标供电" in text2, text2)


def main():
    test_is_link_fault()
    test_mark_link_fault()
    test_flash_error_text()
    print()
    if failures:
        print(f"FAILED: {len(failures)} 项 -> {failures}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
