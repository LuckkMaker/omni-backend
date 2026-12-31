"""ESP32-S3 USB Serial/JTAG channel and Flash API routes."""

from __future__ import annotations

import asyncio
import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.commander_backend import esp_commander_backend
from core.esp_backend import EspError, esp_backend
from core.jtag_backend import jtag_backend

router = APIRouter()


class EspProgramRequest(BaseModel):
    file_path: str = ""
    base_address: int | None = None
    flash_offset: int | None = None
    verify: bool = True
    reset: bool = True
    erase: str = "sector"
    chip: str | None = None
    flash_mode: str | None = None
    flash_freq: str | None = None
    flash_size: str | None = None
    timeout: int = 240
    transport: str = "cdc"


class EspVerifyRequest(BaseModel):
    file_path: str = ""
    base_address: int = 0
    chip: str | None = None
    flash_mode: str | None = None
    flash_freq: str | None = None
    flash_size: str | None = None
    transport: str = "cdc"


class EspEraseRequest(BaseModel):
    type: str = "chip"
    address: int = 0
    size: int = 0
    chip: str | None = None
    flash_size: str | None = None
    transport: str = "cdc"


class EspReadRequest(BaseModel):
    address: int = 0
    size: int = 0
    output_path: str = ""
    flash_size: str | None = None
    transport: str = "cdc"


class EspResetRequest(BaseModel):
    run: bool = True
    transport: str = "cdc"


class EspDebugResetRequest(BaseModel):
    mode: str = "halt"


class EspDebugMemWriteRequest(BaseModel):
    address: int
    width: int = 32
    data: list[int] = []


class EspDebugStepRequest(BaseModel):
    mode: str = "into"


class EspDebugBpRequest(BaseModel):
    address: int | None = None
    file: str | None = None
    line: int | None = None
    length: int = 2
    hardware: bool = True


class EspDebugElfRequest(BaseModel):
    path: str


class EspDebugDisasmRequest(BaseModel):
    address: int
    length: int = 64
    max_instructions: int = 32


class EspDebugBpToggleRequest(BaseModel):
    address: int | None = None
    file: str | None = None
    line: int | None = None
    enabled: bool = True


class EspDebugNameRequest(BaseModel):
    name: str


class EspCommanderExecRequest(BaseModel):
    command: str


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except EspError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None


def _verify_transport(transport: str) -> None:
    if transport not in ("cdc", "jtag"):
        raise HTTPException(status_code=400,
                            detail=f"不支持的 ESP 传输: {transport}（cdc / jtag）")


def _prepare_image(req, options: dict) -> tuple[str, str | None]:
    try:
        return esp_backend.prepare_image(req.file_path, options)
    except EspError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None


@router.get("/esp/channels")
async def list_esp_channels():
    return {"channels": esp_backend.list_channels()}


@router.get("/esp/{uid}/info")
async def info_esp(uid: str):
    return _call(esp_backend.identify, uid)


@router.post("/esp/{uid}/flash/program")
async def program_esp(uid: str, req: EspProgramRequest):
    options = req.model_dump()
    _verify_transport(req.transport)
    path, temp = _prepare_image(req, options)
    try:
        if req.transport == "jtag":
            return _call(
                jtag_backend.program, uid, path,
                req.base_address if req.base_address is not None else (req.flash_offset or 0),
                req.verify, req.reset, req.erase, options,
            )
        return _call(
            esp_backend.program, uid, path,
            req.base_address if req.base_address is not None else (req.flash_offset or 0),
            req.verify, req.reset, req.erase, options,
        )
    finally:
        if temp:
            try:
                os.remove(temp)
            except OSError:
                pass


@router.post("/esp/{uid}/flash/verify")
async def verify_esp(uid: str, req: EspVerifyRequest):
    _verify_transport(req.transport)
    options = req.model_dump()
    path, temp = _prepare_image(req, options)
    try:
        if req.transport == "jtag":
            return _call(jtag_backend.verify, uid, path, req.base_address, options)
        return _call(esp_backend.verify, uid, path, req.base_address, options)
    finally:
        if temp:
            try:
                os.remove(temp)
            except OSError:
                pass


@router.post("/esp/{uid}/flash/erase")
async def erase_esp(uid: str, req: EspEraseRequest):
    _verify_transport(req.transport)
    if req.transport == "jtag":
        return _call(jtag_backend.erase, uid, req.type, req.address, req.size,
                     req.model_dump())
    return _call(esp_backend.erase, uid, req.type, req.address, req.size,
                 req.model_dump())


@router.post("/esp/{uid}/flash/read")
async def read_esp(uid: str, req: EspReadRequest):
    _verify_transport(req.transport)
    if req.transport == "jtag":
        return _call(jtag_backend.readback, uid, req.address, req.size, req.output_path,
                     req.model_dump())
    return _call(esp_backend.readback, uid, req.address, req.size, req.output_path,
                 req.model_dump())


@router.post("/esp/{uid}/reset")
async def reset_esp(uid: str, req: EspResetRequest):
    _verify_transport(req.transport)
    if req.transport == "jtag":
        return _call(jtag_backend.reset, uid, req.run)
    return _call(esp_backend.reset, uid, req.run)


@router.post("/esp/{uid}/debug/session")
async def debug_session_esp(uid: str):
    return _call(jtag_backend.debug_session_info, uid)


@router.delete("/esp/{uid}/debug/session")
async def debug_stop_esp(uid: str):
    return _call(jtag_backend.debug_stop, uid)


@router.get("/esp/{uid}/debug/status")
async def debug_status_esp(uid: str):
    return _call(jtag_backend.debug_status, uid)


@router.post("/esp/{uid}/debug/halt")
async def debug_halt_esp(uid: str):
    return _call(jtag_backend.debug_halt, uid)


@router.post("/esp/{uid}/debug/run")
async def debug_run_esp(uid: str):
    return _call(jtag_backend.debug_run, uid)


@router.post("/esp/{uid}/debug/reset")
async def debug_reset_esp(uid: str, req: EspDebugResetRequest):
    return _call(jtag_backend.debug_reset, uid, req.mode)


@router.post("/esp/{uid}/debug/step")
async def debug_step_esp(uid: str, req: EspDebugStepRequest):
    return _call(jtag_backend.debug_step, uid, req.mode)


@router.get("/esp/{uid}/debug/bp")
async def debug_bp_list_esp(uid: str):
    return _call(jtag_backend.debug_bp_list, uid)


@router.post("/esp/{uid}/debug/bp")
async def debug_bp_add_esp(uid: str, req: EspDebugBpRequest):
    if req.address is None:
        return _call(jtag_backend.debug_bp_add_source, uid, req.file or "",
                     req.line or 0, req.length)
    return _call(jtag_backend.debug_bp_add, uid, req.address, req.length, req.hardware)


@router.delete("/esp/{uid}/debug/bp")
async def debug_bp_del_esp(uid: str, address: int | None = None):
    if address is None:
        return _call(jtag_backend.debug_bp_clear, uid)
    return _call(jtag_backend.debug_bp_remove, uid, address)


@router.patch("/esp/{uid}/debug/bp")
async def debug_bp_toggle_esp(uid: str, req: EspDebugBpToggleRequest):
    if req.address is None:
        return _call(jtag_backend.debug_bp_set_enabled_source, uid, req.file or "",
                     req.line or 0, req.enabled)
    return _call(jtag_backend.debug_bp_set_enabled, uid, req.address, req.enabled)


@router.get("/esp/{uid}/debug/source/files")
async def debug_source_files_esp(uid: str):
    return _call(jtag_backend.debug_src_files, uid)


@router.get("/esp/{uid}/debug/source/line")
async def debug_source_line_esp(uid: str, address: int):
    return _call(jtag_backend.debug_src_line, uid, address)


@router.get("/esp/{uid}/debug/source/symbol")
async def debug_source_symbol_esp(uid: str, name: str):
    return _call(jtag_backend.debug_src_symbol, uid, name)


@router.get("/esp/{uid}/debug/functions")
async def debug_functions_esp(uid: str, filter: str = "", offset: int = 0, limit: int = 200):
    return _call(jtag_backend.debug_functions, uid, filter, offset, limit)


@router.get("/esp/{uid}/debug/callgraph")
async def debug_callgraph_esp(uid: str, address: int):
    return _call(jtag_backend.debug_callgraph, uid, address)


@router.post("/esp/{uid}/debug/hover")
async def debug_hover_esp(uid: str, req: EspDebugNameRequest):
    return _call(jtag_backend.debug_eval, uid, req.name)


@router.post("/esp/{uid}/debug/watch/eval")
async def debug_watch_eval_esp(uid: str, req: EspDebugNameRequest):
    return _call(jtag_backend.debug_eval, uid, req.name)


@router.get("/esp/{uid}/debug/regs")
async def debug_regs_esp(uid: str):
    return _call(jtag_backend.debug_regs, uid)


@router.post("/esp/{uid}/debug/elf")
async def debug_elf_load_esp(uid: str, req: EspDebugElfRequest):
    return _call(jtag_backend.elf_load, uid, req.path)


@router.get("/esp/{uid}/debug/elf")
async def debug_elf_info_esp(uid: str):
    return _call(jtag_backend.elf_info, uid)


@router.get("/esp/{uid}/debug/stack")
async def debug_stack_esp(uid: str, locals: bool = False):
    return _call(jtag_backend.debug_stack, uid, locals)


@router.post("/esp/{uid}/debug/locals")
async def debug_locals_esp(uid: str):
    return _call(jtag_backend.debug_locals, uid)


@router.post("/esp/{uid}/debug/disasm")
async def debug_disasm_esp(uid: str, req: EspDebugDisasmRequest):
    return _call(jtag_backend.debug_disasm, uid, req.address, req.length,
                 req.max_instructions)


@router.get("/esp/{uid}/debug/mem")
async def debug_mem_read_esp(uid: str, address: int, size: int = 64, width: int = 8):
    return _call(jtag_backend.debug_mem_read, uid, address, size, width)


@router.post("/esp/{uid}/debug/mem")
async def debug_mem_write_esp(uid: str, req: EspDebugMemWriteRequest):
    return _call(jtag_backend.debug_mem_write, uid, req.address, req.width, req.data)


# ── Commander adapter (ARM-compatible command/result shape) ──────────────

@router.get("/esp/commander/commands")
async def esp_commander_commands():
    """Command catalog without a connected device (used while disconnected)."""
    return {"commands": esp_commander_backend.get_commands()}


@router.get("/esp/{uid}/commander/commands")
async def esp_commander_commands_for(uid: str):
    commands = await asyncio.to_thread(esp_commander_backend.get_commands, uid)
    return {"commands": commands}


@router.post("/esp/{uid}/commander/exec")
async def esp_commander_exec(uid: str, req: EspCommanderExecRequest):
    """Execute one allow-listed ESP Commander command and return plain text output."""
    return await asyncio.to_thread(esp_commander_backend.execute, uid, req.command)
