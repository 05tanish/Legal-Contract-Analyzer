"""Structured application logging and low-cardinality Prometheus metrics."""
import json
import logging
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response


@contextmanager
def profile_stage(stage: str, correlation_id: str, **fields):
    """Log a stage duration on success or failure without recording payloads."""
    started = time.perf_counter()
    outcome = "ok"
    try:
        yield
    except BaseException as exc:
        outcome = "error"
        fields["exception_class"] = type(exc).__name__
        # Provider errors can contain request details. Keep logs useful without
        # copying response bodies, URLs, credentials, or contract text.
        status = getattr(exc, "status_code", None)
        fields["safe_error_message"] = (
            f"External operation returned HTTP {status}"
            if isinstance(status, int)
            else "Stage operation failed; inspect the server traceback"
        )
        raise
    finally:
        logging.getLogger("performance").info(
            "stage_completed",
            extra={
                "request_id": correlation_id,
                "stage": stage,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "outcome": outcome,
                **fields,
            },
        )


REQUESTS = Counter(
    "http_requests_total",
    "Completed HTTP requests",
    ("method", "route", "status_code"),
)
REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds",
    ("method", "route"),
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)


class JsonFormatter(logging.Formatter):
    """Emit one JSON object per record; never serialize request or contract data."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = getattr(record, "request_id", None)
        if request_id:
            entry["request_id"] = request_id
        for field in (
            "method", "route", "status_code", "duration_ms", "stage", "outcome",
            "audit_id", "contract_id", "model", "request_count", "item_count",
            "provider", "token_count", "cost_usd",
            "failed_rules",
            "exception_class", "safe_error_message", "retry_attempt",
        ):
            value = getattr(record, field, None)
            if value is not None:
                entry[field] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
    # Uvicorn's default access logger includes the raw URL (including query
    # strings). Route all access records through our JSON formatter instead.
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.handlers.clear()
    access_logger.disabled = True


class RequestObservabilityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("x-request-id", "")[:128] or str(uuid.uuid4())
        request.state.request_id = request_id
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            elapsed = time.perf_counter() - started
            route = getattr(request.scope.get("route"), "path", "unmatched")
            # Route templates prevent IDs and user data from becoming metric labels.
            REQUESTS.labels(request.method, route, str(status)).inc()
            REQUEST_DURATION.labels(request.method, route).observe(elapsed)
            logging.getLogger("http").info(
                "request_completed",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "route": route,
                    "status_code": status,
                    "duration_ms": round(elapsed * 1000, 2),
                },
            )


def metrics_response() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
