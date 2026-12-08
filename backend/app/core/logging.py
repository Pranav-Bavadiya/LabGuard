"""Centralised logging configuration for the LabGuard backend.

Features
--------
* Rotating log files, one per component (so you can ``tail -f`` just what you need):

  ============  ==========================================================
  app.log       everything (DEBUG+)
  access.log    one line per HTTP request (method, path, status, ms, user)
  router.log    API layer (``app.api.*``)
  auth.log      authentication / authorisation events (``app.auth``)
  database.log  MongoDB + repositories (``app.db.*`` / ``app.repositories.*``)
  parser.log    document parsing, storage and ZIP handling
  detection.log detection services, pipeline stages, plagiarism engines
  errors.log    WARNING and above from anywhere (with tracebacks)
  ============  ==========================================================

* Every record carries a ``request_id`` and ``user_id`` (set by the request
  middleware) so one request can be followed across all files:
  ``grep a1b2c3d4 logs/*.log``.
* Configurable via environment / ``.env``:
  ``LOG_LEVEL`` (default DEBUG), ``LOG_CONSOLE_LEVEL`` (default INFO),
  ``LOG_DIR`` (default ``logs``), ``LOG_JSON`` (``true`` => JSON lines).
* Helpers: :func:`log_timing`, :func:`timed`, :func:`mask_email`.

Logger names may be ``app.x`` or ``backend.app.x`` depending on how uvicorn is
started; component routing therefore looks for the ``app`` segment rather than
a fixed prefix.
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import json
import logging
import logging.handlers
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        pass

# --------------------------------------------------------------------------
# Request context (populated by RequestLoggingMiddleware)
# --------------------------------------------------------------------------
request_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)
user_id_ctx: contextvars.ContextVar[str] = contextvars.ContextVar(
    "user_id", default="-"
)

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
LOG_FORMAT = (
    "%(asctime)s | %(levelname)-8s | req=%(request_id)s user=%(user_id)s | "
    "%(name)s:%(funcName)s:%(lineno)d | %(message)s"
)
MAX_LOG_SIZE = 10 * 1024 * 1024  # 10 MB
BACKUP_COUNT = 5


def _env(name: str, default: str) -> str:
    """Read a setting from the process env, falling back to ``.env`` settings."""
    value = os.getenv(name)
    if value:
        return value
    try:  # pydantic-settings reads .env, os.environ does not
        from .settings import get_settings

        return str(getattr(get_settings(), name.lower(), None) or default)
    except Exception:
        return default


LOGS_DIR = Path(_env("LOG_DIR", "logs"))
LOGS_DIR.mkdir(parents=True, exist_ok=True)

APP_LOG_FILE = LOGS_DIR / "app.log"
ACCESS_LOG_FILE = LOGS_DIR / "access.log"
ROUTER_LOG_FILE = LOGS_DIR / "router.log"
AUTH_LOG_FILE = LOGS_DIR / "auth.log"
DATABASE_LOG_FILE = LOGS_DIR / "database.log"
PARSER_LOG_FILE = LOGS_DIR / "parser.log"
DETECTION_LOG_FILE = LOGS_DIR / "detection.log"
ERROR_LOG_FILE = LOGS_DIR / "errors.log"

ACCESS_LOGGER_NAME = "app.access"
AUTH_LOGGER_NAME = "app.auth"


# --------------------------------------------------------------------------
# Filters / formatters
# --------------------------------------------------------------------------
class ContextFilter(logging.Filter):
    """Inject request_id / user_id into every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_ctx.get()
        record.user_id = user_id_ctx.get()
        return True


def _component(logger_name: str) -> str:
    """Return the first segment after ``app`` (``app.api.v1.x`` -> ``api``)."""
    parts = logger_name.split(".")
    if "app" in parts:
        idx = parts.index("app")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return ""


class ComponentFilter(logging.Filter):
    """Pass only records emitted by the given component(s)."""

    def __init__(self, *components: str, exclude_names: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.components = set(components)
        self.exclude_names = exclude_names

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name in self.exclude_names:
            return False
        return _component(record.name) in self.components


class _NameFilter(logging.Filter):
    def __init__(self, name: str) -> None:
        super().__init__()
        self.target = name

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name == self.target


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, LOG_DATE_FORMAT),
            "level": record.levelname,
            "logger": record.name,
            "func": record.funcName,
            "line": record.lineno,
            "request_id": getattr(record, "request_id", "-"),
            "user_id": getattr(record, "user_id", "-"),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def _file_handler(
    path: Path,
    formatter: logging.Formatter,
    level: int = logging.DEBUG,
    flt: logging.Filter | None = None,
) -> logging.Handler:
    handler = logging.handlers.RotatingFileHandler(
        path, maxBytes=MAX_LOG_SIZE, backupCount=BACKUP_COUNT, encoding="utf-8"
    )
    handler.setLevel(level)
    handler.setFormatter(formatter)
    if flt is not None:
        handler.addFilter(flt)
    return handler


# --------------------------------------------------------------------------
# Setup
# --------------------------------------------------------------------------
_configured = False


def setup_logging() -> None:
    """Configure logging for the whole application (idempotent)."""
    global _configured
    if _configured:
        return

    level = getattr(logging, _env("LOG_LEVEL", "DEBUG").upper(), logging.DEBUG)
    console_level = getattr(
        logging, _env("LOG_CONSOLE_LEVEL", "INFO").upper(), logging.INFO
    )
    use_json = _env("LOG_JSON", "false").lower() in {"1", "true", "yes"}

    formatter: logging.Formatter = (
        JsonFormatter()
        if use_json
        else logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    )
    # Access log is intentionally compact; request id + user are in the message.
    access_formatter = logging.Formatter(
        "%(asctime)s | req=%(request_id)s | %(message)s", datefmt=LOG_DATE_FORMAT
    )

    root = logging.getLogger()
    root.setLevel(level)
    for h in root.handlers[:]:
        root.removeHandler(h)

    ctx = ContextFilter()

    # Console
    console = logging.StreamHandler()
    console.setLevel(console_level)
    console.setFormatter(formatter)
    console.addFilter(ctx)
    root.addHandler(console)

    handlers: list[logging.Handler] = [
        # everything
        _file_handler(APP_LOG_FILE, formatter),
        # warnings / errors from anywhere, incl. third parties
        _file_handler(ERROR_LOG_FILE, formatter, logging.WARNING),
        # components
        _file_handler(
            ROUTER_LOG_FILE,
            formatter,
            flt=ComponentFilter("api", exclude_names=(ACCESS_LOGGER_NAME,)),
        ),
        _file_handler(DATABASE_LOG_FILE, formatter, flt=ComponentFilter("db", "repositories")),
        _file_handler(
            PARSER_LOG_FILE, formatter, flt=ComponentFilter("storage", "zipsubmission")
        ),
        _file_handler(DETECTION_LOG_FILE, formatter, flt=_DetectionFilter()),
        _file_handler(AUTH_LOG_FILE, formatter, flt=_NameFilter(AUTH_LOGGER_NAME)),
        _file_handler(ACCESS_LOG_FILE, access_formatter, flt=_NameFilter(ACCESS_LOGGER_NAME)),
    ]
    for h in handlers:
        h.addFilter(ctx)
        root.addHandler(h)

    # Access logger: don't spam the console/app.log twice with the same line.
    logging.getLogger(ACCESS_LOGGER_NAME).setLevel(logging.INFO)

    # uvicorn: our middleware does access logging
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)

    # Noisy third parties
    for noisy in ("pymongo", "motor", "urllib3", "asyncio", "multipart", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _configured = True

    log = logging.getLogger(__name__)
    log.info("=" * 80)
    log.info(
        "Logging initialised | level=%s console=%s json=%s dir=%s pid=%s",
        logging.getLevelName(level),
        logging.getLevelName(console_level),
        use_json,
        LOGS_DIR.resolve(),
        os.getpid(),
    )
    log.info("=" * 80)


class _DetectionFilter(logging.Filter):
    """pipeline / plagiarism engines plus detection-related services."""

    _SERVICE_PREFIXES = ("detection", "report", "cluster", "progress")

    def filter(self, record: logging.LogRecord) -> bool:
        component = _component(record.name)
        if component in {"pipeline", "plagiarism"}:
            return True
        if component == "services":
            return record.name.split(".")[-1].startswith(self._SERVICE_PREFIXES)
        return False


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def get_logger(name: str) -> logging.Logger:
    """Return a logger (typically ``get_logger(__name__)``)."""
    return logging.getLogger(name)


def get_auth_logger() -> logging.Logger:
    """Logger for authentication / authorisation events (-> auth.log)."""
    return logging.getLogger(AUTH_LOGGER_NAME)


def mask_email(email: str | None) -> str:
    """``alice@example.com`` -> ``al***@example.com`` (keeps logs PII-light)."""
    if not email or "@" not in email:
        return "-"
    local, _, domain = email.partition("@")
    return f"{local[:2]}***@{domain}"


@contextmanager
def log_timing(
    logger: logging.Logger,
    operation: str,
    level: int = logging.DEBUG,
    warn_after_s: float | None = None,
    **fields: Any,
) -> Iterator[None]:
    """Log start / end / duration (and failures) of a block.

    ``with log_timing(logger, "extract_text", doc_id=doc_id): ...``
    """
    extra = " ".join(f"{k}={v}" for k, v in fields.items())
    logger.log(level, "▶ %s started %s", operation, extra)
    start = time.perf_counter()
    try:
        yield
    except Exception:
        logger.exception(
            "✖ %s failed after %.1f ms %s",
            operation,
            (time.perf_counter() - start) * 1000,
            extra,
        )
        raise
    elapsed = time.perf_counter() - start
    lvl = logging.WARNING if warn_after_s and elapsed > warn_after_s else level
    logger.log(lvl, "✔ %s finished in %.1f ms %s", operation, elapsed * 1000, extra)


def timed(logger: logging.Logger | None = None, level: int = logging.DEBUG) -> Callable:
    """Decorator version of :func:`log_timing` for sync and async functions."""

    def decorator(func: Callable) -> Callable:
        log = logger or logging.getLogger(func.__module__)
        name = func.__qualname__

        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def awrapper(*args: Any, **kwargs: Any) -> Any:
                with log_timing(log, name, level):
                    return await func(*args, **kwargs)

            return awrapper

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with log_timing(log, name, level):
                return func(*args, **kwargs)

        return wrapper

    return decorator


__all__ = [
    "setup_logging",
    "get_logger",
    "get_auth_logger",
    "log_timing",
    "timed",
    "mask_email",
    "request_id_ctx",
    "user_id_ctx",
    "LOGS_DIR",
    "APP_LOG_FILE",
    "ACCESS_LOG_FILE",
    "ROUTER_LOG_FILE",
    "AUTH_LOG_FILE",
    "DATABASE_LOG_FILE",
    "PARSER_LOG_FILE",
    "DETECTION_LOG_FILE",
    "ERROR_LOG_FILE",
]
