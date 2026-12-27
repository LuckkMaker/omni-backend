"""ESP32-S3 USB Serial/JTAG channel and Flash API routes."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.esp_backend import EspError, esp_backend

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


class EspVerifyRequest(BaseModel):
    file_path: str = ""
    base_address: int = 0
    chip: str | None = None
    flash_mode: str | None = None
    flash_freq: str | None = None
    flash_size: str | None = None


class EspEraseRequest(BaseModel):
    type: str = "chip"
    address: int = 0
    size: int = 0
    chip: str | None = None
    flash_size: str | None = None


class EspReadRequest(BaseModel):
    address: int = 0
    size: int = 0
    output_path: str = ""
    flash_size: str | None = None


class EspResetRequest(BaseModel):
    run: bool = True


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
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
    return _call(
        esp_backend.program, uid, req.file_path,
        req.base_address if req.base_address is not None else (req.flash_offset or 0),
        req.verify, req.reset, req.erase, options,
    )


@router.post("/esp/{uid}/flash/verify")
async def verify_esp(uid: str, req: EspVerifyRequest):
    return _call(esp_backend.verify, uid, req.file_path, req.base_address,
                 req.model_dump())


@router.post("/esp/{uid}/flash/erase")
async def erase_esp(uid: str, req: EspEraseRequest):
    return _call(esp_backend.erase, uid, req.type, req.address, req.size,
                 req.model_dump())


@router.post("/esp/{uid}/flash/read")
async def read_esp(uid: str, req: EspReadRequest):
    return _call(esp_backend.readback, uid, req.address, req.size, req.output_path,
                 req.model_dump())


@router.post("/esp/{uid}/reset")
async def reset_esp(uid: str, req: EspResetRequest):
    return _call(esp_backend.reset, uid, req.run)
