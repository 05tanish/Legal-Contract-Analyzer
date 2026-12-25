"""Structured application logging and low-cardinality Prometheus metrics."""
import json
import logging
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.responses import Response


@contextmanager
def profile_stage(stage: str, correlation_id: str, **fields):
    """Log a stage duration on success or failure without recording payloads.

    Yields a mutable dict so callers can mark handled errors or skipped steps
    (for example ``stage_state["outcome"] = "error"``) instead of falsely
    reporting ``outcome="ok"``.
    """
    started = time.perf_counter()
    stage_state: dict = {"outcome": "ok"}
    try:
        yield stage_state
    except BaseException as exc:
        stage_state["outcome"] = "error"
        stage_state["exception_class"] = type(exc).__name__
        # Provider errors can contain request details. Keep logs useful without
        # copying response bodies, URLs, credentials, or contract text.
        status = getattr(exc, "status_code", None)
        stage_state["safe_error_message"] = (
            f"External operation returned HTTP {status}"
            if isinstance(status, int)
            else "Stage operation failed; inspect the server traceback"
        )
        raise
    finally:
        outcome = stage_state.pop("outcome", "ok")
        logging.getLogger("performance").info(
            "stage_completed",
            extra={
                "request_id": correlation_id,
                "stage": stage,
                "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                "outcome": outcome,
                **fields,
                **stage_state,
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
RESPONSE_FIRST_BODY_DURATION = Histogram(
    "http_response_first_body_seconds",
    "Time from request start until the first response body bytes are sent",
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
            "provider", "token_count", "input_tokens", "output_tokens", "prompt_chars",
            "queue_wait_ms", "cost_usd",
            "failed_rules",
            "exception_class", "error_class", "safe_error_message", "retry_attempt", "stream_completed",
            "pid", "worker_id", "hostname", "job_id", "batch_size", "stale_point_count",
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


class RequestObservabilityMiddleware:
    """Pure ASGI timing that includes all streamed response body sends."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request_id = next((value.decode("latin-1") for key, value in scope.get("headers", [])
                           if key.lower() == b"x-request-id"), "")[:128] or str(uuid.uuid4())
        state = scope.setdefault("state", {})
        if state is None:
            state = {}
            scope["state"] = state
        state["request_id"] = request_id
        started = time.perf_counter()
        first_body_at = None
        status = 500
        finished = False
        method = scope.get("method", "UNKNOWN")

        async def observed_send(message):
            nonlocal first_body_at, status, finished
            if message.get("type") == "http.response.start":
                status = int(message.get("status", 500))
                # Preserve an upstream value only when supplied deliberately.
                headers = list(message.get("headers", []))
                if not any(key.lower() == b"x-request-id" for key, _ in headers):
                    headers.append((b"x-request-id", request_id.encode("latin-1")))
                message["headers"] = headers
            elif message.get("type") == "http.response.body":
                if message.get("body") and first_body_at is None:
                    first_body_at = time.perf_counter()
                    route = getattr(scope.get("route"), "path", "unmatched")
                    RESPONSE_FIRST_BODY_DURATION.labels(method, route).observe(first_body_at - started)
                if not message.get("more_body", False):
                    finished = True
            await send(message)

        try:
            await self.app(scope, receive, observed_send)
        finally:
            elapsed = time.perf_counter() - started
            route = getattr(scope.get("route"), "path", "unmatched")
            REQUESTS.labels(method, route, str(status)).inc()
            REQUEST_DURATION.labels(method, route).observe(elapsed)
            logging.getLogger("http").info(
                "request_completed",
                extra={"request_id": request_id, "method": method, "route": route,
                       "status_code": status, "duration_ms": round(elapsed * 1000, 2),
                       "stream_completed": finished},
            )


def metrics_response() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
