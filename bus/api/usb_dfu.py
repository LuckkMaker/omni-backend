"""USB DFU REST API over WinUSB (MS OS 2.0, inbox winusb.sys)."""

from __future__ import annotations

import base64
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from core.usb_dfu_winusb import DfuManager

router = APIRouter()
dfu_manager = DfuManager()


class OpenRequest(BaseModel):
    id: str = Field("cli")
    path: str | None = None
    vid: int | None = Field(None, ge=0, le=0xFFFF)
    pid: int | None = Field(None, ge=0, le=0xFFFF)
    interface: int | None = Field(None, ge=0, le=255)
    timeout_ms: int = Field(1000, ge=1, le=60000)


class SessionRequest(BaseModel):
    id: str = Field("cli")


class DetachRequest(BaseModel):
    id: str = Field("cli")
    timeout_ms: int = Field(0, ge=0, le=0xFFFF)


class DownloadRequest(BaseModel):
    id: str = Field("cli")
    address: int = Field(..., ge=0, le=0xFFFFFFFF)
    dataB64: str
    erase: bool = True


class UploadRequest(BaseModel):
    id: str = Field("cli")
    address: int = Field(..., ge=0, le=0xFFFFFFFF)
    length: int = Field(..., ge=0)


def _decode_b64(text: str) -> bytes | None:
    try:
        return base64.b64decode(text, validate=True)
    except Exception:  # noqa: BLE001
        return None


@router.get("/devices")
async def dfu_devices():
    return dfu_manager.devices()


@router.post("/open")
async def dfu_open(req: OpenRequest):
    return dfu_manager.open(
        req.id,
        path=req.path,
        vid=req.vid,
        pid=req.pid,
        interface=req.interface,
        timeout_ms=req.timeout_ms,
    )


@router.post("/close")
async def dfu_close(req: SessionRequest):
    return dfu_manager.close(req.id)


@router.get("/status")
async def dfu_status(id: str = "cli"):
    return dfu_manager.status(id)


@router.post("/detach")
async def dfu_detach(req: DetachRequest):
    return dfu_manager.detach(req.id, timeout_ms=req.timeout_ms)


@router.post("/download")
async def dfu_download(req: DownloadRequest):
    data = _decode_b64(req.dataB64)
    if data is None:
        return {"success": False, "code": "dfu_invalid", "error": "dataB64 不是合法 base64"}
    return dfu_manager.download(req.id, req.address, data, erase=req.erase)


@router.post("/upload")
async def dfu_upload(req: UploadRequest):
    result: dict[str, Any] = dfu_manager.upload(req.id, req.address, req.length)
    if result.get("success") and "data" in result:
        raw = result.pop("data")
        result["dataB64"] = base64.b64encode(raw).decode("ascii")
    return result


@router.post("/leave")
async def dfu_leave(req: SessionRequest):
    return dfu_manager.leave(req.id)
