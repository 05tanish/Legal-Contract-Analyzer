from __future__ import annotations

import time
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core import rate_limiter as rl_mod
from app.core.rate_limiter import (
    DistributedRateLimiter,
    InMemorySlidingWindowBackend,
    RateLimitMiddleware,
    RateLimitPolicy,
    RedisAsyncBackend,
    UpstashRestBackend,
    extract_client_identifier,
    match_rate_limit_policy,
)
from app.core.security import create_access_token


class _FakeEvalRedis:
    """In-process async Redis double implementing EVAL return contract."""

    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.calls: list[tuple] = []
        self._store: dict[str, list[tuple[int, str]]] = {}

    async def eval(self, script, numkeys, key, now_ms, window_ms, limit, member):
        if self.fail:
            raise ConnectionError("redis unreachable")
        self.calls.append((numkeys, key, now_ms, window_ms, limit, member))
        assert numkeys == 1
        assert "ZREMRANGEBYSCORE" in script
        now_ms = int(now_ms)
        window_ms = int(window_ms)
        limit = int(limit)
        entries = [(ts, m) for ts, m in self._store.get(key, []) if ts > now_ms - window_ms]
        if len(entries) >= limit:
            reset_ms = entries[0][0] + window_ms
            self._store[key] = entries
            return [0, 0, reset_ms, max(1000, reset_ms - now_ms)]
        entries.append((now_ms, member))
        self._store[key] = entries
        reset_ms = entries[0][0] + window_ms
        return [1, max(0, limit - len(entries)), reset_ms, 0]

    async def aclose(self):
        pass


def _make_scope(method="POST", path="/api/v1/auth/login", headers=None, client=("203.0.113.10", 12345)):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
        "client": client,
    }


def test_policy_matching_and_bypasses():
    assert match_rate_limit_policy("GET", "/health") is None
    assert match_rate_limit_policy("GET", "/api/v1/health") is None
    assert match_rate_limit_policy("GET", "/metrics") is None
    assert match_rate_limit_policy("OPTIONS", "/api/v1/auth/login") is None
    assert match_rate_limit_policy("HEAD", "/api/v1/contracts/abc") is None
    assert match_rate_limit_policy("GET", "/assets/index.js") is None

    assert match_rate_limit_policy("POST", "/api/v1/auth/login").name == "auth"
    assert match_rate_limit_policy("POST", "/api/v1/contracts/upload").name == "upload"
    assert match_rate_limit_policy("POST", "/api/v1/contracts/123/reindex").name == "upload"
    assert match_rate_limit_policy("POST", "/api/v1/audit/123").name == "audit"
    assert match_rate_limit_policy("GET", "/api/v1/audit/123/stream").name == "audit"
    assert match_rate_limit_policy("GET", "/api/v1/audit/123/latest").name == "default"
    assert match_rate_limit_policy("POST", "/api/v1/chat").name == "chat"
    assert match_rate_limit_policy("POST", "/api/v1/legal/seed").name == "admin"
    assert match_rate_limit_policy("POST", "/api/v1/system/cleanup").name == "admin"
    assert match_rate_limit_policy("GET", "/api/v1/contracts/123").name == "default"


def test_client_identifier_hashes_keys_and_prevents_xff_and_token_spoofing(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_TRUST_PROXY_HEADERS", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_TRUSTED_PROXY_HOPS", 1)

    # Attacker prepends spoofed IP; rightmost untrusted hop (203.0.113.55) must win.
    s1 = _make_scope(headers=[(b"x-forwarded-for", b"1.2.3.4, 203.0.113.55")])
    s2 = _make_scope(headers=[(b"x-forwarded-for", b"9.9.9.9, 203.0.113.55")])
    k1 = extract_client_identifier(s1, "auth")
    k2 = extract_client_identifier(s2, "auth")
    assert k1 == k2
    assert "203.0.113.55" not in k1

    # Auth endpoints ignore Bearer tokens so token rotation cannot bypass brute-force limit.
    token = create_access_token({"sub": "user-42", "email": "u@example.com"})
    s_auth_tok = _make_scope(headers=[(b"authorization", f"Bearer {token}".encode("latin-1"))])
    s_auth_anon = _make_scope()
    assert extract_client_identifier(s_auth_tok, "auth") == extract_client_identifier(s_auth_anon, "auth")

    # Non-auth endpoints key by verified user sub (ignoring invalid tokens).
    s_api_valid = _make_scope(path="/api/v1/chat", headers=[(b"authorization", f"Bearer {token}".encode("latin-1"))])
    s_api_fake = _make_scope(path="/api/v1/chat", headers=[(b"authorization", b"Bearer forged.jwt.value")])
    assert extract_client_identifier(s_api_valid, "chat") != extract_client_identifier(s_api_fake, "chat")
    assert extract_client_identifier(s_api_fake, "chat") == extract_client_identifier(_make_scope(path="/api/v1/chat"), "chat")


@pytest.mark.asyncio
async def test_redis_backend_atomic_sliding_window_and_expiry():
    fake = _FakeEvalRedis()
    backend = RedisAsyncBackend("redis://unused", client=fake)
    policy = RateLimitPolicy("auth", limit=2, window_seconds=10)
    t0 = 1_700_000_000_000

    d1 = await backend.check("rl:auth:k1", policy, t0)
    d2 = await backend.check("rl:auth:k1", policy, t0 + 1000)
    d3 = await backend.check("rl:auth:k1", policy, t0 + 2000)
    d4 = await backend.check("rl:auth:k1", policy, t0 + 10_001)

    assert d1.allowed and d1.remaining == 1
    assert d2.allowed and d2.remaining == 0
    assert (not d3.allowed) and d3.retry_after_seconds >= 1
    assert d4.allowed  # oldest entry aged past 10s sliding window


@pytest.mark.asyncio
async def test_upstash_rest_backend_executes_eval_and_parses_result():
    seen = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["json"] = request.read()
        return httpx.Response(200, json={"result": [1, 4, 1_700_000_060_000, 0]})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer secret-tok"},
    )
    backend = UpstashRestBackend("https://example.upstash.io", "secret-tok", client=client)
    decision = await backend.check("rl:chat:k1", RateLimitPolicy("chat", 5, 60), 1_700_000_000_000)
    assert decision.allowed is True
    assert decision.remaining == 4
    assert decision.backend == "upstash_rest"
    assert seen["auth"] == "Bearer secret-tok"
    assert b"EVAL" in seen["json"]
    await backend.close()


@pytest.mark.asyncio
async def test_circuit_breaker_fail_open_vs_fail_closed(monkeypatch):
    failing = _FakeEvalRedis(fail=True)
    primary = RedisAsyncBackend("redis://unused", client=failing)
    limiter = DistributedRateLimiter(primary_backend=primary, fallback_backend=InMemorySlidingWindowBackend())
    policy = RateLimitPolicy("upload", limit=1, window_seconds=60)
    scope = _make_scope(path="/api/v1/contracts/upload")

    monkeypatch.setattr(settings, "RATE_LIMIT_FAIL_CLOSED", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_REDIS_RETRY_COOLDOWN_SECONDS", 30.0)
    d1 = await limiter.check(scope, policy)
    d2 = await limiter.check(scope, policy)
    assert d1.allowed and d1.degraded and d1.backend == "memory_fallback"
    assert (not d2.allowed) and d2.degraded and d2.backend == "memory_fallback"

    # Fail-closed blocks with fail_closed_error=True
    limiter_fc = DistributedRateLimiter(primary_backend=primary, fallback_backend=InMemorySlidingWindowBackend())
    monkeypatch.setattr(settings, "RATE_LIMIT_FAIL_CLOSED", True)
    d_fc = await limiter_fc.check(scope, policy)
    assert (not d_fc.allowed) and d_fc.fail_closed_error


def test_middleware_returns_429_with_headers_and_skips_health(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_AUTH_PER_MINUTE", 2)
    monkeypatch.setattr(settings, "RATE_LIMIT_FAIL_CLOSED", False)

    fake = _FakeEvalRedis()
    limiter = DistributedRateLimiter(primary_backend=RedisAsyncBackend("redis://unused", client=fake))

    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, limiter=limiter)

    @app.get("/health")
    async def health():
        return {"ok": True}

    @app.post("/api/v1/auth/login")
    async def login():
        return {"ok": True}

    client = TestClient(app)
    assert client.get("/health").status_code == 200
    r1 = client.post("/api/v1/auth/login")
    r2 = client.post("/api/v1/auth/login")
    r3 = client.post("/api/v1/auth/login")

    assert r1.status_code == 200 and r1.headers["x-ratelimit-remaining"] == "1"
    assert r2.status_code == 200 and r2.headers["x-ratelimit-remaining"] == "0"
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) >= 1
    assert r3.headers["x-ratelimit-limit"] == "2"
    assert r3.headers["x-ratelimit-remaining"] == "0"


def test_middleware_returns_503_when_fail_closed(monkeypatch):
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_FAIL_CLOSED", True)

    failing = _FakeEvalRedis(fail=True)
    limiter = DistributedRateLimiter(primary_backend=RedisAsyncBackend("redis://unused", client=failing))

    app = FastAPI()
    app.add_middleware(RateLimitMiddleware, limiter=limiter)

    @app.post("/api/v1/contracts/upload")
    async def upload():
        return {"ok": True}

    client = TestClient(app)
    res = client.post("/api/v1/contracts/upload")
    assert res.status_code == 503
    assert int(res.headers["retry-after"]) >= 1


@pytest.mark.asyncio
async def test_health_exposes_safe_rate_limiter_diagnostics(monkeypatch):
    monkeypatch.setattr(settings, "UPSTASH_REDIS_REST_URL", "https://secret-upstash.example")
    monkeypatch.setattr(settings, "UPSTASH_REDIS_REST_TOKEN", "super-secret-token")
    rl_mod.rate_limiter.reset_for_tests()
    try:
        from app.main import health_check

        payload = await health_check()
        assert "rate_limiter" in payload
        diag = payload["rate_limiter"]
        assert diag["backend"] == "upstash_rest"
        assert "super-secret-token" not in str(diag)
        assert "secret-upstash.example" not in str(diag)
    finally:
        rl_mod.rate_limiter.reset_for_tests()
