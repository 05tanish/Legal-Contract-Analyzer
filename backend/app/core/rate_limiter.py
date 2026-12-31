"""Production Redis-backed sliding-window rate limiter with pure ASGI middleware.

Supports:
- Standard Redis (``redis://`` / ``rediss://``) via atomic Lua sliding-window script.
- Upstash Redis REST API (``UPSTASH_REDIS_REST_URL`` + ``UPSTASH_REDIS_REST_TOKEN``)
  via ``POST /`` atomic ``EVAL`` without extra SDK dependencies.
- Bounded in-memory sliding-window fallback for local dev or fail-open outages,
  guarded by a circuit-breaker cooldown so Redis outages never stall requests.

Keys are HMAC-SHA256 hashed with ``SECRET_KEY`` so raw IPs and user IDs are never
stored in Redis, emitted in logs, or used as Prometheus labels.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import math
import os
import re
import time
from typing import Optional
import uuid

import httpx
from prometheus_client import Counter

from app.core.config import settings
from app.core.security import decode_access_token

logger = logging.getLogger("rate_limiter")

_DEFAULT_LOCAL_REDIS_URL = "redis://localhost:6379/0"
_IN_MEMORY_MAX_KEYS = 10_000

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

local cutoff = now_ms - window_ms
redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local count = redis.call('ZCARD', key)

if count >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local reset_ms = now_ms + window_ms
    if oldest and oldest[2] then
        reset_ms = tonumber(oldest[2]) + window_ms
    end
    local retry_after_ms = math.max(1000, reset_ms - now_ms)
    return {0, 0, reset_ms, retry_after_ms}
end

redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms + 1000)
local new_count = count + 1
local remaining = math.max(0, limit - new_count)
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local reset_ms = now_ms + window_ms
if oldest and oldest[2] then
    reset_ms = tonumber(oldest[2]) + window_ms
end
return {1, remaining, reset_ms, 0}
"""

RATE_LIMIT_DECISIONS = Counter(
    "rate_limit_requests_total",
    "Rate limiter decisions",
    ("policy", "outcome"),
)


@dataclass(frozen=True)
class RateLimitPolicy:
    name: str
    limit: int
    window_seconds: int


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    policy: str
    limit: int
    remaining: int
    reset_epoch: int
    retry_after_seconds: int
    backend: str
    degraded: bool = False
    fail_closed_error: bool = False


_UPLOAD_RE = re.compile(r"^/contracts/(?:upload|[^/]+/(?:retry-indexing|reindex))/?$")
_AUDIT_RE = re.compile(r"^/audit/[^/]+(?:/stream)?/?$")
_AUTH_RE = re.compile(r"^/auth/(?:login|register|google)/?$")
_CHAT_RE = re.compile(r"^/chat/?$")
_ADMIN_RE = re.compile(r"^/(?:legal/(?:seed|ingest-pdf)|system/cleanup)/?$")


def match_rate_limit_policy(method: str, path: str) -> Optional[RateLimitPolicy]:
    """Return the applicable policy for an HTTP request, or None to bypass."""
    upper_method = method.upper()
    if upper_method in ("OPTIONS", "HEAD"):
        return None
    prefix = settings.API_V1_PREFIX.rstrip("/")
    if not path.startswith(prefix + "/"):
        return None
    rel = path[len(prefix):]
    if rel.rstrip("/") == "/health":
        return None

    window = max(1, int(settings.RATE_LIMIT_WINDOW_SECONDS))
    if upper_method == "POST" and _AUTH_RE.match(rel):
        return RateLimitPolicy("auth", max(1, int(settings.RATE_LIMIT_AUTH_PER_MINUTE)), window)
    if upper_method == "POST" and _UPLOAD_RE.match(rel):
        return RateLimitPolicy("upload", max(1, int(settings.RATE_LIMIT_UPLOAD_PER_MINUTE)), window)
    if (upper_method in ("POST", "GET")) and _AUDIT_RE.match(rel):
        if upper_method == "GET" and not rel.rstrip("/").endswith("/stream"):
            return RateLimitPolicy("default", max(1, int(settings.RATE_LIMIT_DEFAULT_PER_MINUTE)), window)
        return RateLimitPolicy("audit", max(1, int(settings.RATE_LIMIT_AUDIT_PER_MINUTE)), window)
    if upper_method == "POST" and _CHAT_RE.match(rel):
        return RateLimitPolicy("chat", max(1, int(settings.RATE_LIMIT_CHAT_PER_MINUTE)), window)
    if upper_method == "POST" and _ADMIN_RE.match(rel):
        return RateLimitPolicy("admin", max(1, int(settings.RATE_LIMIT_ADMIN_PER_MINUTE)), window)
    return RateLimitPolicy("default", max(1, int(settings.RATE_LIMIT_DEFAULT_PER_MINUTE)), window)


def _header_value(scope: dict, target_name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key.lower() == target_name:
            return value.decode("latin-1").strip()
    return ""


def extract_client_identifier(scope: dict, policy_name: str) -> str:
    """Return a privacy-preserving HMAC-hashed identifier (no raw IP or user ID)."""
    raw_id = ""
    # Always key auth brute-force endpoints by client IP so rotating bearer headers cannot bypass limits.
    if policy_name != "auth":
        auth_header = _header_value(scope, b"authorization")
        if auth_header.startswith("Bearer "):
            payload = decode_access_token(auth_header[7:].strip())
            if payload and payload.get("sub"):
                raw_id = f"user:{payload['sub']}"

    if not raw_id:
        client = scope.get("client")
        ip = client[0] if client and client[0] else "unknown"
        if settings.RATE_LIMIT_TRUST_PROXY_HEADERS:
            xff = _header_value(scope, b"x-forwarded-for")
            if xff:
                parts = [p.strip() for p in xff.split(",") if p.strip()]
                if parts:
                    hops = max(1, int(settings.RATE_LIMIT_TRUSTED_PROXY_HOPS))
                    idx = max(0, len(parts) - hops)
                    ip = parts[idx]
        raw_id = f"ip:{ip}"

    digest = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        raw_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:24]
    return digest


def _parse_lua_result(raw, *, policy: RateLimitPolicy, backend: str) -> RateLimitDecision:
    allowed_flag, remaining, reset_ms, retry_after_ms = (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
    allowed = allowed_flag == 1
    reset_epoch = max(0, math.ceil(reset_ms / 1000.0))
    retry_after = 0 if allowed else max(1, math.ceil(retry_after_ms / 1000.0))
    return RateLimitDecision(
        allowed=allowed,
        policy=policy.name,
        limit=policy.limit,
        remaining=max(0, remaining),
        reset_epoch=reset_epoch,
        retry_after_seconds=retry_after,
        backend=backend,
    )


class InMemorySlidingWindowBackend:
    """Bounded process-local sliding-window store used for local dev or fail-open fallback."""

    name = "memory"

    def __init__(self, max_keys: int = _IN_MEMORY_MAX_KEYS):
        self._max_keys = max(100, max_keys)
        self._buckets: OrderedDict[str, deque[int]] = OrderedDict()

    async def check(self, key: str, policy: RateLimitPolicy, now_ms: int) -> RateLimitDecision:
        window_ms = policy.window_seconds * 1000
        cutoff = now_ms - window_ms
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = deque()
            self._buckets[key] = bucket
        else:
            self._buckets.move_to_end(key)

        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= policy.limit:
            reset_ms = bucket[0] + window_ms
            retry_after_ms = max(1000, reset_ms - now_ms)
            return _parse_lua_result((0, 0, reset_ms, retry_after_ms), policy=policy, backend=self.name)

        bucket.append(now_ms)
        while len(self._buckets) > self._max_keys:
            self._buckets.popitem(last=False)

        reset_ms = bucket[0] + window_ms
        remaining = max(0, policy.limit - len(bucket))
        return _parse_lua_result((1, remaining, reset_ms, 0), policy=policy, backend=self.name)

    async def close(self) -> None:
        self._buckets.clear()


class RedisAsyncBackend:
    """Standard Redis backend using ``redis.asyncio`` and atomic Lua EVAL."""

    name = "redis"

    def __init__(self, redis_url: str, timeout_seconds: float = 1.5, client=None):
        self._redis_url = redis_url
        self._timeout = max(0.2, float(timeout_seconds))
        self._client = client

    def _get_client(self):
        if self._client is None:
            import redis.asyncio as aioredis

            self._client = aioredis.from_url(
                self._redis_url,
                decode_responses=True,
                socket_connect_timeout=self._timeout,
                socket_timeout=self._timeout,
                health_check_interval=30,
            )
        return self._client

    async def check(self, key: str, policy: RateLimitPolicy, now_ms: int) -> RateLimitDecision:
        client = self._get_client()
        window_ms = policy.window_seconds * 1000
        member = f"{now_ms}:{uuid.uuid4().hex}"
        raw = await asyncio.wait_for(
            client.eval(_SLIDING_WINDOW_LUA, 1, key, now_ms, window_ms, policy.limit, member),
            timeout=self._timeout,
        )
        return _parse_lua_result(raw, policy=policy, backend=self.name)

    async def close(self) -> None:
        if self._client is not None:
            close_fn = getattr(self._client, "aclose", None) or getattr(self._client, "close", None)
            if close_fn is not None:
                res = close_fn()
                if asyncio.iscoroutine(res):
                    await res
            self._client = None


class UpstashRestBackend:
    """Upstash Redis REST backend executing the same atomic Lua EVAL script."""

    name = "upstash_rest"

    def __init__(self, rest_url: str, rest_token: str, timeout_seconds: float = 1.5, client: Optional[httpx.AsyncClient] = None):
        self._url = rest_url.rstrip("/")
        self._token = rest_token
        self._timeout = max(0.2, float(timeout_seconds))
        self._client = client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        return self._client

    async def check(self, key: str, policy: RateLimitPolicy, now_ms: int) -> RateLimitDecision:
        client = self._get_client()
        window_ms = policy.window_seconds * 1000
        member = f"{now_ms}:{uuid.uuid4().hex}"
        resp = await client.post(
            self._url,
            json=["EVAL", _SLIDING_WINDOW_LUA, 1, key, now_ms, window_ms, policy.limit, member],
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Upstash REST returned HTTP {resp.status_code}")
        payload = resp.json()
        if payload.get("error"):
            raise RuntimeError("Upstash REST returned command error")
        return _parse_lua_result(payload["result"], policy=policy, backend=self.name)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


class DistributedRateLimiter:
    """Coordinates primary Redis/Upstash backend with circuit-breaker memory fallback."""

    def __init__(self, primary_backend=None, fallback_backend=None):
        self._explicit_primary = primary_backend is not None
        self._primary = primary_backend
        self._fallback = fallback_backend or InMemorySlidingWindowBackend()
        self._open_until_monotonic = 0.0
        self._last_error_class: Optional[str] = None
        self._last_degraded_log = 0.0

    def _resolve_primary(self):
        if self._explicit_primary:
            return self._primary
        if self._primary is not None:
            return self._primary

        rest_url = (settings.UPSTASH_REDIS_REST_URL or "").strip()
        rest_token = (settings.UPSTASH_REDIS_REST_TOKEN or "").strip()
        if rest_url and rest_token:
            self._primary = UpstashRestBackend(
                rest_url, rest_token, timeout_seconds=settings.RATE_LIMIT_REDIS_TIMEOUT_SECONDS
            )
            return self._primary

        explicit_rl_url = (settings.RATE_LIMIT_REDIS_URL or "").strip()
        redis_url = explicit_rl_url or (settings.REDIS_URL or "").strip()
        redis_configured = bool(explicit_rl_url) or (
            bool(redis_url) and (redis_url != _DEFAULT_LOCAL_REDIS_URL or "REDIS_URL" in os.environ)
        )
        if redis_configured:
            self._primary = RedisAsyncBackend(
                redis_url, timeout_seconds=settings.RATE_LIMIT_REDIS_TIMEOUT_SECONDS
            )
        return self._primary

    def get_diagnostics(self) -> dict:
        primary = self._resolve_primary()
        circuit_open = time.monotonic() < self._open_until_monotonic
        return {
            "enabled": bool(settings.RATE_LIMIT_ENABLED),
            "backend": primary.name if primary is not None else "memory",
            "redis_configured": primary is not None,
            "fail_closed": bool(settings.RATE_LIMIT_FAIL_CLOSED),
            "circuit_open": circuit_open,
            "last_error_class": self._last_error_class if circuit_open else None,
            "policies_per_minute": {
                "auth": int(settings.RATE_LIMIT_AUTH_PER_MINUTE),
                "upload": int(settings.RATE_LIMIT_UPLOAD_PER_MINUTE),
                "audit": int(settings.RATE_LIMIT_AUDIT_PER_MINUTE),
                "chat": int(settings.RATE_LIMIT_CHAT_PER_MINUTE),
                "admin": int(settings.RATE_LIMIT_ADMIN_PER_MINUTE),
                "default": int(settings.RATE_LIMIT_DEFAULT_PER_MINUTE),
            },
        }

    def _log_degraded(self, exc: Exception, fail_closed: bool) -> None:
        now = time.monotonic()
        if now - self._last_degraded_log < 30.0:
            return
        self._last_degraded_log = now
        logger.warning(
            "rate_limiter_backend_unavailable",
            extra={
                "stage": "rate_limit",
                "outcome": "error" if fail_closed else "degraded",
                "error_class": type(exc).__name__,
                "safe_error_message": (
                    "Redis unavailable; failing closed with HTTP 503."
                    if fail_closed
                    else "Redis unavailable; using bounded in-memory sliding-window fallback."
                ),
            },
        )

    async def check(self, scope: dict, policy: RateLimitPolicy) -> RateLimitDecision:
        client_hash = extract_client_identifier(scope, policy.name)
        key = f"rl:{policy.name}:{client_hash}"
        now_ms = int(time.time() * 1000)

        primary = self._resolve_primary()
        if primary is None:
            decision = await self._fallback.check(key, policy, now_ms)
            outcome = "allowed" if decision.allowed else "blocked"
            RATE_LIMIT_DECISIONS.labels(policy.name, outcome).inc()
            return decision

        if time.monotonic() < self._open_until_monotonic:
            if settings.RATE_LIMIT_FAIL_CLOSED:
                RATE_LIMIT_DECISIONS.labels(policy.name, "error_blocked").inc()
                return RateLimitDecision(
                    allowed=False,
                    policy=policy.name,
                    limit=policy.limit,
                    remaining=0,
                    reset_epoch=int(time.time()) + policy.window_seconds,
                    retry_after_seconds=max(1, int(settings.RATE_LIMIT_REDIS_RETRY_COOLDOWN_SECONDS)),
                    backend=primary.name,
                    degraded=True,
                    fail_closed_error=True,
                )
            fb = await self._fallback.check(key, policy, now_ms)
            RATE_LIMIT_DECISIONS.labels(policy.name, "degraded_allow" if fb.allowed else "degraded_block").inc()
            return RateLimitDecision(
                allowed=fb.allowed,
                policy=fb.policy,
                limit=fb.limit,
                remaining=fb.remaining,
                reset_epoch=fb.reset_epoch,
                retry_after_seconds=fb.retry_after_seconds,
                backend="memory_fallback",
                degraded=True,
            )

        try:
            decision = await primary.check(key, policy, now_ms)
            self._last_error_class = None
            RATE_LIMIT_DECISIONS.labels(policy.name, "allowed" if decision.allowed else "blocked").inc()
            return decision
        except Exception as exc:
            self._last_error_class = type(exc).__name__
            cooldown = max(1.0, float(settings.RATE_LIMIT_REDIS_RETRY_COOLDOWN_SECONDS))
            self._open_until_monotonic = time.monotonic() + cooldown
            self._log_degraded(exc, bool(settings.RATE_LIMIT_FAIL_CLOSED))
            if settings.RATE_LIMIT_FAIL_CLOSED:
                RATE_LIMIT_DECISIONS.labels(policy.name, "error_blocked").inc()
                return RateLimitDecision(
                    allowed=False,
                    policy=policy.name,
                    limit=policy.limit,
                    remaining=0,
                    reset_epoch=int(time.time()) + policy.window_seconds,
                    retry_after_seconds=max(1, int(cooldown)),
                    backend=primary.name,
                    degraded=True,
                    fail_closed_error=True,
                )
            fb = await self._fallback.check(key, policy, now_ms)
            RATE_LIMIT_DECISIONS.labels(policy.name, "degraded_allow" if fb.allowed else "degraded_block").inc()
            return RateLimitDecision(
                allowed=fb.allowed,
                policy=fb.policy,
                limit=fb.limit,
                remaining=fb.remaining,
                reset_epoch=fb.reset_epoch,
                retry_after_seconds=fb.retry_after_seconds,
                backend="memory_fallback",
                degraded=True,
            )

    def reset_for_tests(self) -> None:
        self._open_until_monotonic = 0.0
        self._last_error_class = None
        if not self._explicit_primary:
            self._primary = None
        if isinstance(self._fallback, InMemorySlidingWindowBackend):
            self._fallback._buckets.clear()

    async def close(self) -> None:
        if self._primary is not None:
            await self._primary.close()
        await self._fallback.close()


rate_limiter = DistributedRateLimiter()


class RateLimitMiddleware:
    """Pure ASGI middleware that enforces rate limits without buffering SSE or uploads."""

    def __init__(self, app, limiter: Optional[DistributedRateLimiter] = None):
        self.app = app
        self.limiter = limiter or rate_limiter

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not settings.RATE_LIMIT_ENABLED:
            await self.app(scope, receive, send)
            return

        policy = match_rate_limit_policy(scope.get("method", "GET"), scope.get("path", ""))
        if policy is None:
            await self.app(scope, receive, send)
            return

        decision = await self.limiter.check(scope, policy)
        rl_headers = [
            (b"x-ratelimit-limit", str(decision.limit).encode("latin-1")),
            (b"x-ratelimit-remaining", str(decision.remaining).encode("latin-1")),
            (b"x-ratelimit-reset", str(decision.reset_epoch).encode("latin-1")),
        ]
        if decision.degraded:
            rl_headers.append((b"x-ratelimit-backend", decision.backend.encode("latin-1")))

        if not decision.allowed:
            status_code = 503 if decision.fail_closed_error else 429
            detail = (
                "Rate limiting service is temporarily unavailable. Please try again shortly."
                if decision.fail_closed_error
                else "Too many requests. Please slow down and try again shortly."
            )
            body = json.dumps({"detail": detail}).encode("utf-8")
            headers = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("latin-1")),
                (b"retry-after", str(decision.retry_after_seconds).encode("latin-1")),
                *rl_headers,
            ]
            await send({"type": "http.response.start", "status": status_code, "headers": headers})
            await send({"type": "http.response.body", "body": body, "more_body": False})
            return

        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(rl_headers)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)
