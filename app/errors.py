"""One error shape for every failure: {"error": {"code", "message", "field"}}."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class AppError(Exception):
    status = 400

    def __init__(
        self, code: str, message: str, *, field: str | None = None, status: int | None = None
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        if status is not None:
            self.status = status


class NotFound(AppError):
    status = 404

    def __init__(self, what: str):
        super().__init__(f"{what}_not_found", f"{what.replace('_', ' ').capitalize()} not found")


class Conflict(AppError):
    status = 409


class Unauthorized(AppError):
    status = 401

    def __init__(self, message: str = "Log in to continue"):
        super().__init__("unauthorized", message)


class Forbidden(AppError):
    status = 403

    def __init__(self, message: str = "You don't have access to this"):
        super().__init__("forbidden", message)


def error_body(
    code: str, message: str, field: str | None = None
) -> dict[str, dict[str, str | None]]:
    return {"error": {"code": code, "message": message, "field": field}}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(error_body(exc.code, exc.message, exc.field), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {"msg": "Invalid request", "loc": ()}
        loc = [str(p) for p in first.get("loc", ()) if p not in ("body", "query", "path")]
        return JSONResponse(
            error_body("invalid_request", str(first.get("msg")), ".".join(loc) or None),
            status_code=422,
        )
