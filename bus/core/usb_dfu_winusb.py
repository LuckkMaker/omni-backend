"""WinUSB transport and session manager for the omni DFU examples.

WinUSB is bound through MS OS 2.0 descriptors in the firmware, so the host uses
the inbox Windows driver and does not need a custom signed kernel driver.
"""

from __future__ import annotations

from typing import Any

from core.usb_dfu import (
    DFU_REQ_ABORT,
    DFU_REQ_CLRSTATUS,
    DFU_REQ_DETACH,
    DFU_REQ_DNLOAD,
    DFU_REQ_GETSTATE,
    DFU_REQ_GETSTATUS,
    DFU_REQ_UPLOAD,
    DFU_STATE_DFU_UPLOAD_IDLE,
    DfuDevice,
    DfuDeviceInfo,
    DfuError,
    DfuStatus,
)
from core.usb_winusb import WinUsbError, WinUsbManager

#: The firmware uses the standard omni WinUSB example interface GUID.
DFU_WINUSB_GUIDS = ["{12345678-1234-5678-1234-567812345678}"]
DFU_DEVICE_IDS = {(0xC251, 0x0018), (0xC251, 0x001A), (0xC251, 0x001E)}

_DFU_CLASS_OUT = 0x21
_DFU_CLASS_IN = 0xA1
_DFU_DESCRIPTOR_TYPE = 0x21


def _le16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 2], "little")


def _parse_interfaces(blob: bytes, interface: int) -> tuple[bytes | None, bytes | None]:
    """Return the matching interface descriptor and the DFU functional descriptor."""
    offset = 0
    iface = None
    func = None
    while offset + 2 <= len(blob):
        length = blob[offset]
        if length < 2 or offset + length > len(blob):
            break
        dtype = blob[offset + 1]
        if dtype == 4 and length >= 9 and blob[offset + 2] == interface:
            iface = blob[offset:offset + length]
        elif dtype == _DFU_DESCRIPTOR_TYPE and length >= 9:
            func = blob[offset:offset + length]
        offset += length
    return iface, func


def _error(code: str, message: str, **extra: Any) -> dict:
    return {"success": False, "code": code, "error": message, **extra}


def _exception(exc: Exception) -> dict:
    if isinstance(exc, DfuError):
        result = _error(exc.code, str(exc))
        if exc.status is not None:
            result["status"] = exc.status
        if exc.state is not None:
            result["state"] = exc.state
        return result
    if isinstance(exc, WinUsbError):
        return _error("winusb_transfer_failed", str(exc))
    return _error("dfu_error", str(exc))


class WinUsbDfuTransport:
    """DfuTransport backed by a single WinUSB interface handle."""

    def __init__(self, session: Any, *, interface: int | None = None) -> None:
        self._session = session
        self.interface = int(session.device.interface_number if interface is None else interface)
        self._info: DfuDeviceInfo | None = None

    def _control(self, request_type: int, request: int, value: int,
                 length: int, data: bytes = b"") -> bytes:
        return self._session.control(
            request_type=request_type,
            request=request,
            value=value,
            index=self.interface,
            length=length,
            data=data,
        )

    def _descriptor(self, value: int, length: int, index: int = 0) -> bytes:
        return self._session.control(
            request_type=0x80,
            request=6,
            value=value,
            index=index,
            length=length,
            data=b"",
        )

    def _string_descriptor(self, index: int) -> str:
        if not index:
            return ""
        head = self._descriptor(0x0300 | index, 2, 0x0409)
        if len(head) < 2:
            return ""
        length = head[0]
        if length <= 2:
            return ""
        raw = self._descriptor(0x0300 | index, length, 0x0409)
        return raw[2:length].decode("utf-16-le", errors="replace").rstrip("\x00")

    def _read_info(self) -> DfuDeviceInfo:
        header = self._descriptor(0x0200, 9)
        if len(header) < 4:
            raise DfuError("dfu_descriptor_error", "无法读取配置描述符")
        total = min(_le16(header, 2), 4096)
        blob = self._descriptor(0x0200, total)
        iface, func = _parse_interfaces(blob, self.interface)
        if func is None:
            try:
                func = self._session.control(
                    request_type=0x81,
                    request=6,
                    value=0x2100,
                    index=self.interface,
                    length=9,
                    data=b"",
                )
            except Exception:  # noqa: BLE001 - optional fallback for devices without inline descriptor
                func = None
        protocol = iface[7] if iface is not None else int(
            getattr(self._session.device, "interface_protocol", 0) or 0
        )
        attributes = func[2] if func is not None and len(func) >= 9 else 0
        transfer_size = _le16(func, 5) if func is not None and len(func) >= 7 else 0
        bcd_version = _le16(func, 7) if func is not None and len(func) >= 9 else 0
        layout = self._string_descriptor(iface[8] if iface is not None else 0)
        return DfuDeviceInfo(
            vid=int(self._session.device.vid),
            pid=int(self._session.device.pid),
            interface=self.interface,
            protocol=protocol,
            attributes=attributes,
            transfer_size=transfer_size or 1024,
            bcd_dfu_version=bcd_version,
            layout=layout,
        )

    def get_info(self) -> DfuDeviceInfo:
        if self._info is None:
            self._info = self._read_info()
        return self._info

    def get_status(self) -> DfuStatus:
        raw = self._control(_DFU_CLASS_IN, DFU_REQ_GETSTATUS, 0, 6)
        if len(raw) < 6:
            raise DfuError("dfu_short_response",
                           f"GETSTATUS 返回 {len(raw)} 字节，期望 6 字节")
        poll = raw[1] | (raw[2] << 8) | (raw[3] << 16)
        return DfuStatus(raw[0], poll, raw[4], raw[5])

    def get_state(self) -> int:
        raw = self._control(_DFU_CLASS_IN, DFU_REQ_GETSTATE, 0, 1)
        if len(raw) < 1:
            raise DfuError("dfu_short_response", "GETSTATE 未返回状态字节")
        return raw[0]

    def clear_status(self) -> None:
        self._control(_DFU_CLASS_OUT, DFU_REQ_CLRSTATUS, 0, 0)

    def abort(self) -> None:
        self._control(_DFU_CLASS_OUT, DFU_REQ_ABORT, 0, 0)

    def detach(self, timeout_ms: int) -> None:
        self._control(_DFU_CLASS_OUT, DFU_REQ_DETACH, timeout_ms & 0xFFFF, 0)

    def dnload(self, block: int, data: bytes) -> None:
        payload = bytes(data)
        self._control(_DFU_CLASS_OUT, DFU_REQ_DNLOAD, block & 0xFFFF, len(payload), payload)

    def upload(self, block: int, length: int) -> bytes:
        return self._control(_DFU_CLASS_IN, DFU_REQ_UPLOAD, block & 0xFFFF, length)

    def close(self) -> None:
        self._session.close()


class DfuManager:
    """Manage DFU protocol sessions over WinUSB."""

    def __init__(self, winusb: WinUsbManager | None = None) -> None:
        import threading

        self._winusb = winusb or WinUsbManager()
        self._sessions: dict[str, DfuDevice] = {}
        self._lock = threading.Lock()

    def devices(self) -> dict:
        try:
            result = self._winusb.devices(DFU_WINUSB_GUIDS)
        except Exception as exc:  # noqa: BLE001
            return _exception(exc)
        if not result.get("success", True):
            return result
        devices = []
        for item in result.get("devices") or []:
            vid = int(str(item.get("vid", "0")), 0)
            pid = int(str(item.get("pid", "0")), 0)
            if (vid, pid) in DFU_DEVICE_IDS:
                devices.append(item)
        return {"success": True, "devices": devices}

    def _close(self, session_id: str) -> None:
        with self._lock:
            device = self._sessions.pop(session_id, None)
        if device is not None:
            try:
                device.close()
            except Exception:  # noqa: BLE001
                pass

    def open(self, session_id: str, *, path: str | None = None,
             vid: int | None = None, pid: int | None = None,
             interface: int | None = None, timeout_ms: int = 1000) -> dict:
        listing = self.devices()
        if not listing.get("success", True):
            return listing
        candidates = listing.get("devices") or []
        if path:
            candidates = [item for item in candidates if item.get("path") == path]
        if vid is not None:
            candidates = [item for item in candidates
                          if int(str(item.get("vid", "0")), 0) == int(vid)]
        if pid is not None:
            candidates = [item for item in candidates
                          if int(str(item.get("pid", "0")), 0) == int(pid)]
        if interface is not None:
            candidates = [item for item in candidates
                          if int(item.get("interfaceNumber", 0)) == int(interface)]
        if not candidates:
            return _error(
                "dfu_not_found",
                "未找到 DFU WinUSB 接口：确认已烧录带 MS OS 2.0 描述符的 usbd_dfu "
                "或 usbd_dfu_runtime，且设备已绑定 WinUSB",
            )
        actual_interface = int(candidates[0].get("interfaceNumber", 0))
        self._close(session_id)
        result = self._winusb.open(
            session_id,
            path=candidates[0].get("path"),
            interface=actual_interface,
            timeout_ms=timeout_ms,
            guids=DFU_WINUSB_GUIDS,
        )
        if not result.get("success", True):
            return result
        session = self._winusb.get_session(session_id)
        if session is None:
            self._winusb.close(session_id)
            return _error("winusb_open_failed", "WinUSB 会话创建后不可用")
        device = DfuDevice(WinUsbDfuTransport(session, interface=actual_interface))
        try:
            info = device.info()
        except Exception as exc:  # noqa: BLE001
            self._winusb.close(session_id)
            return _exception(exc)
        with self._lock:
            self._sessions[session_id] = device
        return {"success": True, "id": session_id, "device": info.to_dict()}

    def _get(self, session_id: str) -> DfuDevice | None:
        with self._lock:
            return self._sessions.get(session_id)

    def close(self, session_id: str) -> dict:
        self._close(session_id)
        return {"success": True, "id": session_id}

    def status(self, session_id: str) -> dict:
        device = self._get(session_id)
        if device is None:
            return {"success": True, "connected": False, "id": session_id}
        try:
            info = device.info()
            status = device.status()
        except Exception as exc:  # noqa: BLE001
            return _exception(exc)
        return {
            "success": True,
            "connected": True,
            "id": session_id,
            "info": info.to_dict(),
            "status": status.to_dict(),
        }

    def detach(self, session_id: str, timeout_ms: int = 0) -> dict:
        device = self._get(session_id)
        if device is None:
            return _error("dfu_not_open", f"DFU 会话 {session_id!r} 未打开")
        try:
            device.detach(timeout_ms)
        except Exception as exc:  # noqa: BLE001
            self._close(session_id)
            return _exception(exc)
        self._close(session_id)
        return {"success": True, "id": session_id, "detached": True}

    def download(self, session_id: str, address: int, data: bytes,
                 erase: bool = True) -> dict:
        device = self._get(session_id)
        if device is None:
            return _error("dfu_not_open", f"DFU 会话 {session_id!r} 未打开")
        try:
            device.download(int(address), bytes(data), erase=erase)
        except Exception as exc:  # noqa: BLE001
            return _exception(exc)
        return {
            "success": True,
            "id": session_id,
            "address": f"0x{int(address):08X}",
            "bytes": len(data),
            "erase": erase,
        }

    def upload(self, session_id: str, address: int, length: int) -> dict:
        device = self._get(session_id)
        if device is None:
            return _error("dfu_not_open", f"DFU 会话 {session_id!r} 未打开")
        try:
            data = device.upload(int(address), int(length))
        except Exception as exc:  # noqa: BLE001
            return _exception(exc)
        return {
            "success": True,
            "id": session_id,
            "address": f"0x{int(address):08X}",
            "length": len(data),
            "data": data,
        }

    def leave(self, session_id: str) -> dict:
        device = self._get(session_id)
        if device is None:
            return _error("dfu_not_open", f"DFU 会话 {session_id!r} 未打开")
        try:
            # A non-tolerant WILL_DETACH device resets after the manifest
            # GETSTATUS, so the follow-up transfer can fail by design.
            if device.transport.get_status().state == DFU_STATE_DFU_UPLOAD_IDLE:
                device.transport.abort()
            device.transport.dnload(0, b"")
            try:
                status = device.transport.get_status()
            except WinUsbError:
                status = None
        except Exception as exc:  # noqa: BLE001
            self._close(session_id)
            return _exception(exc)
        self._close(session_id)
        result = {
            "success": True,
            "id": session_id,
            "reset": status is None,
            "closed": True,
        }
        if status is not None:
            result["status"] = status.to_dict()
        return result
