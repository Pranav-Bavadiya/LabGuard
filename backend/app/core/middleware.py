"""HTTP middleware + exception handlers that produce request-level logs."""

from __future__ import annotations

import base64
import json
import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .logging import ACCESS_LOGGER_NAME, request_id_ctx, user_id_ctx

access_logger = logging.getLogger(ACCESS_LOGGER_NAME)
logger = logging.getLogger(__name__)

SLOW_REQUEST_SECONDS = 2.0
# Query-string keys whose values must never be logged.
_SENSITIVE_KEYS = {"token", "password", "access_token", "id_token", "secret"}


def _user_from_authorization(header: str | None) -> str:
    """Best-effort, *unverified* user id from a Bearer JWT (for log context only)."""
    if not header or not header.lower().startswith("bearer "):
        return "-"
    try:
        segment = header.split(" ", 1)[1].split(".")[1]
        segment += "=" * (-len(segment) % 4)
        payload = json.loads(base64.urlsafe_b64decode(segment).decode("utf-8"))
        return str(payload.get("user_id") or payload.get("sub") or "-")
    except Exception:
        return "-"


def _safe_query(request: Request) -> str:
    items = []
    for key, value in request.query_params.multi_items():
        items.append(f"{key}=***" if key.lower() in _SENSITIVE_KEYS else f"{key}={value}")
    return "&".join(items)


def register_logging(app: FastAPI) -> None:
    """Attach request logging middleware and exception handlers to ``app``."""

    @app.middleware("http")
    async def request_logging_middleware(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        rid_token = request_id_ctx.set(request_id)
        uid_token = user_id_ctx.set(
            _user_from_authorization(request.headers.get("authorization"))
        )
        client = request.client.host if request.client else "-"
        query = _safe_query(request)
        path = request.url.path
        start = time.perf_counter()

        logger.debug(
            "→ %s %s%s client=%s content_type=%s content_length=%s ua=%r",
            request.method,
            path,
            f"?{query}" if query else "",
            client,
            request.headers.get("content-type", "-"),
            request.headers.get("content-length", "-"),
            request.headers.get("user-agent", "-"),
        )

        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - start) * 1000
            logger.exception(
                "✖ Unhandled exception on %s %s after %.1f ms",
                request.method,
                path,
                elapsed_ms,
            )
            access_logger.error(
                "%s %s -> 500 %.1fms client=%s user=%s (unhandled exception)",
                request.method,
                path,
                elapsed_ms,
                client,
                user_id_ctx.get(),
            )
            response = JSONResponse(
                status_code=500,
                content={"detail": "Internal server error", "request_id": request_id},
            )
            response.headers["X-Request-ID"] = request_id
            request_id_ctx.reset(rid_token)
            user_id_ctx.reset(uid_token)
            return response

        elapsed = time.perf_counter() - start
        elapsed_ms = elapsed * 1000
        status_code = response.status_code
        if status_code >= 500:
            level = logging.ERROR
        elif status_code >= 400 or elapsed > SLOW_REQUEST_SECONDS:
            level = logging.WARNING
        else:
            level = logging.INFO

        access_logger.log(
            level,
            "%s %s%s -> %s %.1fms client=%s user=%s%s",
            request.method,
            path,
            f"?{query}" if query else "",
            status_code,
            elapsed_ms,
            client,
            user_id_ctx.get(),
            " SLOW" if elapsed > SLOW_REQUEST_SECONDS else "",
        )
        response.headers["X-Request-ID"] = request_id
        request_id_ctx.reset(rid_token)
        user_id_ctx.reset(uid_token)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def _http_exc(request: Request, exc: StarletteHTTPException):
        level = logging.ERROR if exc.status_code >= 500 else logging.WARNING
        logger.log(
            level,
            "HTTP %s on %s %s: %s",
            exc.status_code,
            request.method,
            request.url.path,
            exc.detail,
        )
        return await http_exception_handler(request, exc)

    @app.exception_handler(RequestValidationError)
    async def _validation_exc(request: Request, exc: RequestValidationError):
        # Log only location + message; never the submitted input (may hold passwords).
        problems = [
            f"{'.'.join(str(p) for p in err.get('loc', ()))}: {err.get('msg')}"
            for err in exc.errors()
        ]
        logger.warning(
            "Validation failed (422) on %s %s: %s",
            request.method,
            request.url.path,
            "; ".join(problems),
        )
        return await request_validation_exception_handler(request, exc)
