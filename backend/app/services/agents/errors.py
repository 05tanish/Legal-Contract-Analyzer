from __future__ import annotations

import asyncio
import random

from pydantic import ValidationError

_PERMANENT_CLIENT_STATUSES = frozenset({400, 401, 403, 404, 422})
_QUOTA_CODES = frozenset({"insufficient_quota", "billing_hard_limit_reached"})
_QUOTA_MARKERS = (
    "insufficient_quota",
    "no credits remaining",
    "exceeded your current quota",
    "billing_hard_limit_reached",
)


def is_quota_exhausted(exc: BaseException) -> bool:
    """Return True for non-retryable billing/quota exhaustion errors."""
    code = str(getattr(exc, "code", "") or "").lower()
    if code in _QUOTA_CODES:
        return True
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err_obj = body.get("error") if isinstance(body.get("error"), dict) else body
        body_code = str(err_obj.get("code", "") or "").lower()
        if body_code in _QUOTA_CODES:
            return True
    message = str(exc).lower()
    return any(marker in message for marker in _QUOTA_MARKERS)


def classify_error(exc: BaseException) -> tuple[str, bool]:
    """Classify an exception into ``(error_category, retryable)``.

    Cancellation is always propagated so callers never swallow task shutdown.
    """
    if isinstance(exc, asyncio.CancelledError):
        raise exc
    if is_quota_exhausted(exc):
        return "quota_exhausted", False

    status = getattr(exc, "status_code", None)
    name = type(exc).__name__

    if isinstance(status, int):
        if status == 429:
            return "rate_limited", True
        if status in _PERMANENT_CLIENT_STATUSES:
            return "permanent_client_error", False
        if 500 <= status < 600:
            return "server_error", True

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or name in {
        "APITimeoutError",
        "TimeoutException",
        "ReadTimeout",
        "ConnectTimeout",
    }:
        return "timeout", True

    if name == "RateLimitError":
        return "rate_limited", True

    if name == "InternalServerError":
        return "server_error", True

    if isinstance(exc, (ConnectionError, OSError)) or name in {
        "APIConnectionError",
        "ConnectError",
        "NetworkError",
        "ResponseHandlingException",
    }:
        return "network_error", True

    if isinstance(exc, (ValidationError, ValueError, TypeError)):
        return "validation_error", False

    return "unknown_error", False


def backoff_delay_seconds(
    attempt: int,
    *,
    base: float = 0.5,
    cap: float = 4.0,
    jitter: float = 0.2,
) -> float:
    """Compute bounded exponential backoff with non-negative jitter."""
    exponent = max(0, int(attempt))
    delay = min(max(0.0, cap), max(0.0, base) * (2 ** exponent))
    return delay + (random.uniform(0.0, jitter) if jitter > 0 else 0.0)


def safe_error_label(exc: BaseException) -> str:
    """Return a non-sensitive identifier (class name and HTTP status if present)."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return f"{type(exc).__name__}({status})"
    return type(exc).__name__
