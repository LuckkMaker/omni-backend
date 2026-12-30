"""Stable API errors mapped from negative wire result codes."""

from __future__ import annotations

from ..protocol import Result

HTTP_STATUS_BY_CODE = {
    int(Result.OK): 200,
    int(Result.EPERM): 409,
    int(Result.ENOENT): 404,
    int(Result.EIO): 502,
    int(Result.ENOMEM): 507,
    int(Result.EBUSY): 409,
    int(Result.ENODEV): 503,
    int(Result.EINVAL): 400,
    int(Result.ERANGE): 400,
    int(Result.ENOTSUP): 501,
}

RESULT_NAMES = {int(item): item.name for item in Result}


class MotorError(Exception):
    """Error exposed to API/UI with wire-compatible code and HTTP status."""

    def __init__(
        self,
        code: int | Result,
        message: str,
        *,
        http_status: int | None = None,
    ) -> None:
        self.code = int(code)
        self.message = message
        self.name = RESULT_NAMES.get(self.code, "EIO" if self.code < 0 else "OK")
        self.http_status = (
            http_status
            if http_status is not None
            else HTTP_STATUS_BY_CODE.get(self.code, 400)
        )
        super().__init__(message)

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "name": self.name,
            "message": self.message,
        }
