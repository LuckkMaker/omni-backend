"""Minimal system information route for the esp service."""

import platform

from fastapi import APIRouter, Request

router = APIRouter()


@router.get("/system/info")
async def system_info(request: Request):
    backend_version = getattr(request.app, "version", "unknown")
    return {
        "app_version": backend_version,
        "backend_version": backend_version,
        "python_version": platform.python_version(),
        "platform": platform.system(),
    }
