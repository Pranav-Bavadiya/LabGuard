"""Automatic call logging for repository classes.

Usage::

    @instrument_repository
    class UserRepository: ...

Every public ``async`` method is wrapped so that each DB operation logs
(DEBUG) its name, a redacted/truncated argument summary, duration and a short
result summary.  Slow queries (> ``SLOW_QUERY_MS``) are logged at WARNING and
exceptions are logged with a traceback before being re-raised.

Logger name is ``app.db.repo.<ClassName>`` so records land in ``database.log``.
"""

from __future__ import annotations

import functools
import inspect
import logging
import time
from typing import Any, Callable, TypeVar

SLOW_QUERY_MS = 500.0
_REDACT_KEYWORDS = ("password", "token", "hash", "secret")
_MAX_VALUE_LEN = 80

T = TypeVar("T", bound=type)


def _short(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        return f"<dict keys={list(value.keys())[:8]}>"
    if isinstance(value, (list, tuple, set)):
        return f"<{type(value).__name__} len={len(value)}>"
    text = repr(value)
    return text if len(text) <= _MAX_VALUE_LEN else text[:_MAX_VALUE_LEN] + "…"


def _summarise_args(sig: inspect.Signature, args: tuple, kwargs: dict) -> str:
    try:
        bound = sig.bind(*args, **kwargs)
    except TypeError:
        return "<unbindable>"
    parts = []
    for name, value in bound.arguments.items():
        if name == "self":
            continue
        if any(k in name.lower() for k in _REDACT_KEYWORDS):
            parts.append(f"{name}=***")
        else:
            parts.append(f"{name}={_short(value)}")
    return ", ".join(parts)


def _summarise_result(result: Any) -> str:
    if result is None:
        return "None"
    if isinstance(result, bool):
        return str(result)
    if isinstance(result, (list, tuple, set)):
        return f"{type(result).__name__}[{len(result)}]"
    if isinstance(result, dict):
        return "dict"
    return type(result).__name__


def _wrap(func: Callable, log: logging.Logger, label: str) -> Callable:
    sig = inspect.signature(func)

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        summary = _summarise_args(sig, args, kwargs)
        start = time.perf_counter()
        try:
            result = await func(*args, **kwargs)
        except Exception:
            log.exception(
                "%s(%s) FAILED after %.1f ms",
                label,
                summary,
                (time.perf_counter() - start) * 1000,
            )
            raise
        elapsed_ms = (time.perf_counter() - start) * 1000
        level = logging.WARNING if elapsed_ms > SLOW_QUERY_MS else logging.DEBUG
        log.log(
            level,
            "%s(%s) -> %s in %.1f ms%s",
            label,
            summary,
            _summarise_result(result),
            elapsed_ms,
            " SLOW QUERY" if level == logging.WARNING else "",
        )
        return result

    return wrapper


def instrument_repository(cls: T) -> T:
    """Class decorator: wrap every public coroutine method with DB call logging."""
    log = logging.getLogger(f"app.db.repo.{cls.__name__}")
    for name, member in list(vars(cls).items()):
        if name.startswith("_"):
            continue
        if inspect.iscoroutinefunction(member):
            setattr(cls, name, _wrap(member, log, f"{cls.__name__}.{name}"))
    return cls
