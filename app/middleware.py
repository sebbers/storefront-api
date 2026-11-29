"""Request id: reuse the caller's X-Request-Id or make one, bind it to the logger, echo it back."""

import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request, Response

REQUEST_ID_HEADER = "X-Request-Id"
log = structlog.get_logger()


async def request_id_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    request_id = request.headers.get(REQUEST_ID_HEADER) or uuid.uuid4().hex
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=request_id)
    request.state.request_id = request_id

    started = time.perf_counter()
    response = await call_next(request)
    log.info(
        "request",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        ms=round((time.perf_counter() - started) * 1000, 1),
    )
    response.headers[REQUEST_ID_HEADER] = request_id
    return response


CSRF_HEADER = "X-Requested-With"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


async def csrf_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Mutations need a custom header, which a cross-site form or image can't send. Together
    with SameSite=Lax cookies this blocks CSRF. Webhooks are exempt (they're signed)."""
    path = request.url.path
    if (
        request.method not in SAFE_METHODS
        and path.startswith("/api/v1/")
        and not path.startswith("/api/v1/webhooks/")
        and not request.headers.get(CSRF_HEADER)
    ):
        from fastapi.responses import JSONResponse

        from app.errors import error_body

        return JSONResponse(error_body("csrf_header_missing", f"Missing {CSRF_HEADER} header"), status_code=403)
    return await call_next(request)
