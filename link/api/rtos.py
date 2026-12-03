"""RTOS View REST API

读取目标上的 RTOS 任务/线程信息，供 omni-cli 与 GUI 复用。
首版只读，不提供任务切换/挂起等写操作。
"""

import asyncio

from fastapi import APIRouter, HTTPException

from core.rtos_backend import RtosError, _ALLOWED_RTOS, rtos_backend

router = APIRouter()


@router.get("/probes/{uid}/zone/rtos")
async def zone_rtos(uid: str, rtos: str = "auto", stack: bool = False):
    """读取 RTOS 任务快照。

    ``rtos`` 取 ``auto`` 或 freertos/rtx5/threadx/zephyr/argon。
    ``stack=1`` 时附带 FreeRTOS 任务栈剩余字节（扫描 0xA5 填充）。
    目标必须已暂停且已加载 ELF。
    """
    rtos_name = None if rtos in (None, "", "auto") else rtos
    if rtos_name is not None and rtos_name not in _ALLOWED_RTOS:
        raise HTTPException(status_code=400, detail=f"不支持的 RTOS：{rtos_name}")

    try:
        return await asyncio.to_thread(
            rtos_backend.list_tasks, uid, rtos_name, stack
        )
    except RtosError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
