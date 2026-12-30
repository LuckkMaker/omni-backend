"""Transport contract shared by pyserial and the in-memory simulator."""

from __future__ import annotations

from typing import Protocol


class TransportError(Exception):
    """Transport read/write failure."""


class PortOpenError(TransportError):
    """Serial port could not be opened (missing/busy)."""


class PortBusyError(PortOpenError):
    """Serial port is held by another backend service."""


class Transport(Protocol):
    def open(self) -> None: ...

    def close(self) -> None: ...

    def write(self, data: bytes) -> None: ...

    def read(self, timeout: float) -> bytes: ...
