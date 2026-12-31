from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.api.v1 import audit as audit_api
from app.core.config import settings
from app.db.models import Base, Contract, ContractChunk, User
from app.schemas.audit import AuditReportResponse, ExtractedFinding
from app.services.agents import workflow as workflow_module
from app.services.agents.errors import backoff_delay_seconds, classify_error, safe_error_label
from app.services.agents.nodes import extractor as extractor_module
from app.services.agents.nodes import retriever as retriever_module
from app.services.rag.hybrid_search import HybridSearchEngine


class _StatusError(Exception):
    def __init__(self, status_code: int, message: str = "error", *, code: str | None = None, body=None):
        super().__init__(message)
        self.status_code = status_code
        if code is not None:
            self.code = code
        if body is not None:
            self.body = body


class _MiniModel(BaseModel):
    count: int


def _base_state(**overrides):
    chunks = [
        {
            "id": "p1",
            "chunk_index": 0,
            "page_number": 1,
            "section_title": "Section 1 Liability",
            "content": "Supplier has unlimited liability for all claims arising hereunder.",
            "is_parent": True,
        },
        {
            "id": "c1",
            "chunk_index": 1,
            "page_number": 1,
            "section_title": "Section 1 Liability",
            "content": "Supplier has unlimited liability for all claims arising hereunder.",
            "parent_id": "p1",
            "is_parent": False,
        },
        {
            "id": "p2",
            "chunk_index": 2,
            "page_number": 2,
            "section_title": "Section 2 Confidentiality",
            "content": "Receiving Party shall maintain strict confidentiality for three years.",
            "is_parent": True,
        },
        {
            "id": "c2",
            "chunk_index": 3,
            "page_number": 2,
            "section_title": "Section 2 Confidentiality",
            "content": "Receiving Party shall maintain strict confidentiality for three years.",
            "parent_id": "p2",
            "is_parent": False,
        },
    ]
    state = {
        "contract_id": "contract-res",
        "contract_text": "Non-Disclosure Agreement. " + " ".join(c["content"] for c in chunks if not c["is_parent"]),
        "contract_type": "NDA",
        "total_pages": 2,
        "playbook_name": "Resilience Playbook",
        "playbook_rules": [
            {"category": "Liability", "standard_requirement": "Cap liability", "severity_if_violated": "HIGH"},
        ],
        "all_chunks": chunks,
        "parent_chunks_map": {c["id"]: c["content"] for c in chunks if c["is_parent"]},
        "retrieved_contexts": {},
        "legal_contexts": {},
        "extracted_findings": [],
        "verified_findings": [],
        "overall_risk_score": 0.0,
        "potential_risk_score": 0.0,
        "potential_risk_count": 0,
        "review_complete": False,
        "risk_level": "LOW",
        "executive_summary": "",
        "query_mode": "CONTRACT_ONLY",
        "request_id": "req-res",
        "audit_id": "aud-res",
        "error": None,
    }
    state.update(overrides)
    return state


def test_error_classification_and_backoff():
    assert classify_error(_StatusError(429, "quota", code="insufficient_quota")) == ("quota_exhausted", False)
    assert classify_error(
        _StatusError(429, "too many", body={"error": {"code": "insufficient_quota"}})
    ) == ("quota_exhausted", False)
    assert classify_error(_StatusError(429, "exceeded your current quota")) == ("quota_exhausted", False)
    assert classify_error(_StatusError(429, "slow down")) == ("rate_limited", True)
    for code in (400, 401, 403, 404, 422):
        assert classify_error(_StatusError(code, "client err")) == ("permanent_client_error", False)
    for code in (500, 502, 503, 504):
        assert classify_error(_StatusError(code, "server err")) == ("server_error", True)
    assert classify_error(TimeoutError("timed out")) == ("timeout", True)
    assert classify_error(asyncio.TimeoutError()) == ("timeout", True)
    assert classify_error(ConnectionError("reset")) == ("network_error", True)
    with pytest.raises(ValidationError) as exc_info:
        _MiniModel(count="not-an-int")
    assert classify_error(exc_info.value) == ("validation_error", False)
    assert classify_error(ValueError("bad value")) == ("validation_error", False)
    assert classify_error(RuntimeError("boom")) == ("unknown_error", False)

    with pytest.raises(asyncio.CancelledError):
        classify_error(asyncio.CancelledError())

    assert safe_error_label(_StatusError(503, "secret")) == "_StatusError(503)"
    assert safe_error_label(TimeoutError("secret")) == "TimeoutError"

    d0 = backoff_delay_seconds(0, base=0.5, cap=4.0, jitter=0.0)
    d1 = backoff_delay_seconds(1, base=0.5, cap=4.0, jitter=0.0)
    d9 = backoff_delay_seconds(9, base=0.5, cap=4.0, jitter=0.0)
    assert (d0, d1, d9) == (0.5, 1.0, 4.0)
    dj = backoff_delay_seconds(1, base=0.5, cap=4.0, jitter=0.2)
    assert 1.0 <= dj <= 1.2


@pytest.mark.asyncio
async def test_qdrant_batch_transient_retry_then_hybrid_recovery(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "RETRIEVAL_MAX_RETRIES", 1)
    chunks = [{"id": "c1", "content": "Section 73 liability damages clause", "page_number": 1}]
    monkeypatch.setattr(
        "app.services.rag.hybrid_search.embedding_service.get_batch_embeddings",
        AsyncMock(return_value=[[0.1, 0.2]]),
    )
    monkeypatch.setattr(
        "app.services.rag.hybrid_search.qdrant_service.assert_embedding_fingerprint",
        lambda *_: None,
    )
    calls = 0

    def flaky_batch(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("transient timeout")
        return [[{"chunk_id": "c1", "content": chunks[0]["content"], "page_number": 1, "score": 0.9}]]

    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense_batch", flaky_batch)
    outcomes = await HybridSearchEngine.search_many_with_outcomes(
        ["Section 73 liability"], "contract-1", chunks, top_k=5
    )
    assert calls == 2
    assert outcomes[0]["error"] is None
    assert outcomes[0]["retrieval_mode"] == "hybrid"
    assert outcomes[0]["fallback_used"] is False
    assert outcomes[0]["retry_attempts"] == 1
    assert outcomes[0]["chunks"][0]["chunk_id"] == "c1"


@pytest.mark.asyncio
async def test_qdrant_outage_uses_bm25_fallback_without_single_query_fanout(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "RETRIEVAL_MAX_RETRIES", 1)
    chunks = [
        {"id": "c1", "content": "Supplier has unlimited liability for all claims.", "page_number": 1},
        {"id": "c2", "content": "Confidentiality lasts three years.", "page_number": 2},
    ]
    monkeypatch.setattr(
        "app.services.rag.hybrid_search.embedding_service.get_batch_embeddings",
        AsyncMock(return_value=[[0.1], [0.2]]),
    )
    monkeypatch.setattr(
        "app.services.rag.hybrid_search.qdrant_service.assert_embedding_fingerprint",
        lambda *_: None,
    )
    single_search = AsyncMock()
    batch_calls = 0

    def always_timeout(*_args, **_kwargs):
        nonlocal batch_calls
        batch_calls += 1
        raise TimeoutError("qdrant unavailable")

    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense_batch", always_timeout)
    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense", single_search)

    outcomes = await HybridSearchEngine.search_many_with_outcomes(
        ["liability claims", "nonexistent xyztoken"], "contract-1", chunks, top_k=5
    )
    assert batch_calls == 2  # 1 initial + 1 bounded retry
    single_search.assert_not_called()

    # Rule 0 recovered via BM25 fallback with provenance tags.
    assert outcomes[0]["error"] is None
    assert outcomes[0]["retrieval_mode"] == "bm25_fallback"
    assert outcomes[0]["fallback_used"] is True
    assert outcomes[0]["error_class"] == "TimeoutError"
    assert outcomes[0]["error_category"] == "timeout"
    assert outcomes[0]["retry_attempts"] == 1
    assert outcomes[0]["chunks"][0]["chunk_id"] == "c1"
    assert outcomes[0]["chunks"][0]["fallback_used"] is True

    # Rule 1 produced zero BM25 hits yet STILL preserves degraded fallback telemetry.
    assert outcomes[1]["error"] is None
    assert outcomes[1]["chunks"] == []
    assert outcomes[1]["retrieval_mode"] == "bm25_fallback"
    assert outcomes[1]["fallback_used"] is True
    assert outcomes[1]["error_category"] == "timeout"

    # Permanent 400 must not retry, yet still falls back to BM25 when sparse index exists.
    batch_calls = 0

    def permanent_400(*_args, **_kwargs):
        nonlocal batch_calls
        batch_calls += 1
        raise _StatusError(400, "bad filter")

    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense_batch", permanent_400)
    outcomes_400 = await HybridSearchEngine.search_many_with_outcomes(
        ["liability claims"], "contract-1", chunks, top_k=5
    )
    assert batch_calls == 1
    assert outcomes_400[0]["retrieval_mode"] == "bm25_fallback"
    assert outcomes_400[0]["error_category"] == "permanent_client_error"
    assert outcomes_400[0]["retry_attempts"] == 0


@pytest.mark.asyncio
async def test_embedding_failure_is_not_masked_by_bm25_fallback(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    chunks = [{"id": "c1", "content": "Unlimited liability.", "page_number": 1}]
    monkeypatch.setattr(
        "app.services.rag.hybrid_search.qdrant_service.assert_embedding_fingerprint",
        lambda *_: None,
    )
    monkeypatch.setattr(
        "app.services.rag.hybrid_search.embedding_service.get_batch_embeddings",
        AsyncMock(side_effect=_StatusError(429, "quota", code="insufficient_quota")),
    )
    outcomes = await HybridSearchEngine.search_many_with_outcomes(
        ["liability"], "contract-1", chunks, top_k=5
    )
    assert isinstance(outcomes[0]["error"], _StatusError)
    assert outcomes[0]["fallback_used"] is False
    assert outcomes[0]["error_category"] == "quota_exhausted"
    assert outcomes[0]["retryable"] is False


@pytest.mark.asyncio
async def test_extractor_fast_fails_quota_exhausted_and_tracks_retries(monkeypatch):
    monkeypatch.setattr(settings, "GROQ_API_KEY", "test-key")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "EXTRACTION_GROUP_SIZE", 1)
    monkeypatch.setattr(settings, "EXTRACTION_MAX_RETRIES", 2)

    attempts = {"quota": 0, "timeout": 0}

    async def create(**kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        if payload["rule_id"] == "rule_0:QuotaRule":
            attempts["quota"] += 1
            raise _StatusError(429, "You exceeded your current quota", code="insufficient_quota")
        attempts["timeout"] += 1
        if attempts["timeout"] == 1:
            raise TimeoutError("temporary hiccup")
        return ExtractedFinding(
            clause_category="RetryRule",
            severity="HIGH",
            original_text="Supplier has unlimited liability.",
            page_number=1,
            playbook_rule="Cap liability",
            deviation_explanation="Uncapped liability",
            proposed_redline="Cap at 12 months fees",
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(extractor_module.llm_router, "get_structured_client", lambda: (client, "mock-model"))

    result = await extractor_module.extractor_node({
        "playbook_rules": [
            {"category": "QuotaRule", "standard_requirement": "Check"},
            {"category": "RetryRule", "standard_requirement": "Cap liability"},
        ],
        "retrieval_rule_outcomes": [
            {"rule_id": "rule_0:QuotaRule", "category": "QuotaRule", "status": "SUCCESS",
             "chunks": [{"content": "Text A.", "page_number": 1}], "retrieval_mode": "hybrid", "fallback_used": False},
            {"rule_id": "rule_1:RetryRule", "category": "RetryRule", "status": "SUCCESS",
             "chunks": [{"content": "Supplier has unlimited liability.", "page_number": 1}],
             "retrieval_mode": "hybrid", "fallback_used": False},
        ],
    })
    assert attempts == {"quota": 1, "timeout": 2}
    o0, o1 = result["extraction_rule_outcomes"]
    assert o0["status"] == "EXTRACTION_FAILED"
    assert o0["error_category"] == "quota_exhausted"
    assert o0["retryable"] is False
    assert o0["retry_count"] == 0
    assert o1["status"] == "EXTRACTED"
    assert o1["retry_count"] == 1
    assert result["audit_coverage"]["error_breakdown"] == {"quota_exhausted": 1}
    assert result["audit_coverage"]["total_retries"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["no_rules", "empty_chunks", "triage_error", "all_retrieval_failed", "zero_findings"])
async def test_conditional_routing_skips_unnecessary_stages(scenario, monkeypatch):
    retriever_spy = AsyncMock(wraps=retriever_module.retriever_node)
    extractor_spy = AsyncMock(wraps=extractor_module.extractor_node)
    verifier_spy = AsyncMock(wraps=workflow_module.verifier_node)
    monkeypatch.setattr(workflow_module, "retriever_node", retriever_spy)
    monkeypatch.setattr(workflow_module, "extractor_node", extractor_spy)
    monkeypatch.setattr(workflow_module, "verifier_node", verifier_spy)

    graph = workflow_module.build_audit_graph()

    if scenario == "no_rules":
        state = _base_state(playbook_rules=[])
        result = await graph.ainvoke(state)
        assert result["routing_trace"] == ["triage", "skip_to_summary:no_playbook_rules", "redline"]
        retriever_spy.assert_not_awaited()
        extractor_spy.assert_not_awaited()
        verifier_spy.assert_not_awaited()
        assert result["review_complete"] is False
        assert result["audit_coverage"]["skip_reason"] == "no_playbook_rules"
    elif scenario == "empty_chunks":
        state = _base_state(all_chunks=[], parent_chunks_map={})
        result = await graph.ainvoke(state)
        assert result["routing_trace"] == ["triage", "skip_to_summary:empty_contract_chunks", "redline"]
        retriever_spy.assert_not_awaited()
        extractor_spy.assert_not_awaited()
        verifier_spy.assert_not_awaited()
        assert result["review_complete"] is False
    elif scenario == "triage_error":
        state = _base_state(error="corrupt_input")
        result = await graph.ainvoke(state)
        assert result["routing_trace"] == ["triage", "skip_to_summary:triage_error", "redline"]
        retriever_spy.assert_not_awaited()
        extractor_spy.assert_not_awaited()
        verifier_spy.assert_not_awaited()
        assert result["review_complete"] is False
    elif scenario == "all_retrieval_failed":
        fake_engine = SimpleNamespace(
            build_sparse_index=lambda chunks: (chunks, None),
            search_many_with_outcomes=AsyncMock(return_value=[{
                "chunks": [], "error": TimeoutError("down"), "retrieval_mode": "none",
                "fallback_used": False, "error_class": "TimeoutError",
                "error_category": "timeout", "retryable": True, "retry_attempts": 1,
            }]),
        )
        monkeypatch.setattr(retriever_module, "hybrid_search_engine", fake_engine)
        result = await graph.ainvoke(_base_state())
        assert result["routing_trace"] == ["triage", "retriever", "skip_to_summary:no_retrieved_evidence", "redline"]
        retriever_spy.assert_awaited_once()
        extractor_spy.assert_not_awaited()
        verifier_spy.assert_not_awaited()
        assert result["audit_coverage"]["failed_rules"] == 1
        assert result["audit_coverage"]["error_breakdown"] == {"timeout": 1}
        assert result["review_complete"] is False
    else:  # zero_findings
        monkeypatch.setattr(settings, "GROQ_API_KEY", "")
        monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
        monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
        fake_engine = SimpleNamespace(
            build_sparse_index=lambda chunks: (chunks, None),
            search_many_with_outcomes=AsyncMock(return_value=[{
                "chunks": [{"chunk_id": "c2", "content": "No triggers here.", "page_number": 2}],
                "error": None, "retrieval_mode": "hybrid", "fallback_used": False,
                "error_class": None, "error_category": None, "retryable": None, "retry_attempts": 0,
            }]),
        )
        monkeypatch.setattr(retriever_module, "hybrid_search_engine", fake_engine)
        result = await graph.ainvoke(_base_state())
        assert result["routing_trace"] == ["triage", "retriever", "extractor", "redline"]
        retriever_spy.assert_awaited_once()
        extractor_spy.assert_awaited_once()
        verifier_spy.assert_not_awaited()
        assert result["review_complete"] is False


@pytest.mark.asyncio
async def test_mixed_failures_end_to_end_coverage_and_sse_response(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "EXTRACTION_GROUP_SIZE", 1)
    monkeypatch.setattr(settings, "EXTRACTION_MAX_RETRIES", 1)
    monkeypatch.setattr(settings, "RETRIEVAL_MAX_RETRIES", 1)

    monkeypatch.setattr(
        "app.services.rag.hybrid_search.embedding_service.get_batch_embeddings",
        AsyncMock(return_value=[[0.1], [0.2], [0.3], [0.4]]),
    )
    monkeypatch.setattr(
        "app.services.rag.hybrid_search.qdrant_service.assert_embedding_fingerprint",
        lambda *_: None,
    )
    # Force partial single-query path via 404 on batch: Rule 1 falls back to BM25 while others stay hybrid.
    monkeypatch.setattr(
        "app.services.rag.hybrid_search.qdrant_service.search_dense_batch",
        lambda *_a, **_kw: (_ for _ in ()).throw(_StatusError(404, "no batch")),
    )

    def single_dense(vector, _contract_id, _limit):
        if vector == [0.2]:
            raise TimeoutError("rule 1 shard timeout")
        if vector == [0.1]:
            return [{"chunk_id": "c1", "content": "Supplier has unlimited liability for all claims arising hereunder.",
                     "page_number": 1, "parent_id": "p1", "score": 0.9}]
        return [{"chunk_id": "c2", "content": "Receiving Party shall maintain strict confidentiality for three years.",
                 "page_number": 2, "parent_id": "p2", "score": 0.8}]

    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense", single_dense)

    llm_calls: dict[str, int] = {}

    async def fake_llm(**kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        rid = payload["rule_id"]
        llm_calls[rid] = llm_calls.get(rid, 0) + 1
        if rid == "rule_0:Liability":
            return ExtractedFinding(
                clause_category="Liability", severity="HIGH",
                original_text="Supplier has unlimited liability for all claims arising hereunder.",
                page_number=1, playbook_rule="Cap liability",
                deviation_explanation="Uncapped liability", proposed_redline="Cap at 12 months fees",
            )
        if rid == "rule_1:Confidentiality":
            return ExtractedFinding(
                clause_category="Confidentiality", severity="LOW",
                original_text="Receiving Party shall maintain strict confidentiality for three years.",
                page_number=2, playbook_rule="Three year confidentiality",
                deviation_explanation="Acceptable duration", proposed_redline="Keep as drafted",
            )
        if rid == "rule_2:Indemnity":
            raise TimeoutError("extraction timeout")
        raise _StatusError(400, "invalid prompt")

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_llm)))
    monkeypatch.setattr(extractor_module.llm_router, "get_structured_client", lambda: (fake_client, "mock-model"))

    rules = [
        {"category": "Liability", "standard_requirement": "Cap liability", "severity_if_violated": "HIGH"},
        {"category": "Confidentiality", "standard_requirement": "Confidentiality three years", "severity_if_violated": "MEDIUM"},
        {"category": "Indemnity", "standard_requirement": "Mutual indemnity", "severity_if_violated": "HIGH"},
        {"category": "Termination", "standard_requirement": "30 day cure", "severity_if_violated": "MEDIUM"},
    ]

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'resilience.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(audit_api, "AsyncSessionLocal", factory)
    monkeypatch.setattr(audit_api, "get_default_playbook_rules", lambda: ("Resilience Playbook", rules))
    audit_api._contract_audit_locks.clear()

    async with factory() as db:
        user = User(id="res-user", email="res@example.com")
        contract = Contract(
            id="c-res", filename="res.pdf", file_path="/tmp/res.pdf",
            file_hash="f" * 64, file_size_bytes=123, user_id="res-user",
            total_pages=2, status="READY", contract_type="NDA",
        )
        chunks = [
            ContractChunk(id="p1", contract_id="c-res", chunk_index=0, page_number=1,
                          section_title="Section 1 Liability", is_parent=True,
                          content="Supplier has unlimited liability for all claims arising hereunder."),
            ContractChunk(id="c1", contract_id="c-res", chunk_index=1, page_number=1,
                          section_title="Section 1 Liability", parent_id="p1", is_parent=False,
                          content="Supplier has unlimited liability for all claims arising hereunder."),
            ContractChunk(id="p2", contract_id="c-res", chunk_index=2, page_number=2,
                          section_title="Section 2 Confidentiality", is_parent=True,
                          content="Receiving Party shall maintain strict confidentiality for three years."),
            ContractChunk(id="c2", contract_id="c-res", chunk_index=3, page_number=2,
                          section_title="Section 2 Confidentiality", parent_id="p2", is_parent=False,
                          content="Receiving Party shall maintain strict confidentiality for three years."),
        ]
        db.add_all([user, contract, *chunks])
        await db.commit()

        monkeypatch.setattr(audit_api, "get_current_user_required", AsyncMock(return_value=user))
        request = Request({
            "type": "http", "method": "GET", "path": "/audit/c-res/stream",
            "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http",
            "state": {"request_id": "req-sse-res"},
        })
        response = await audit_api.stream_contract_audit("c-res", request, None, db)
        frames = []
        async for chunk in response.body_iterator:
            if chunk.startswith("data: "):
                frames.append(json.loads(chunk[6:].strip()))

    terminal = frames[-1]
    assert terminal["status"] == "PARTIAL"
    assert terminal["review_complete"] is False
    cov = terminal["coverage"]
    assert cov == terminal["report"]["coverage"]
    assert cov["total_rules"] == 4
    assert cov["successfully_extracted_rules"] == 2
    assert cov["failed_rules"] == 2
    assert cov["degraded"] is True
    assert cov["degraded_rules"] == 1
    assert cov["bm25_fallback_rules"] == ["rule_1:Confidentiality"]
    assert cov["rules_complete"] is False
    assert cov["complete"] is False
    assert cov["verified_findings"] == 2
    assert cov["verification_counts"] == {"VERIFIED_EXACT": 2}
    assert cov["error_breakdown"] == {"timeout": 2, "permanent_client_error": 1}
    assert cov["total_retries"] == 1
    assert cov["routing_trace"] == ["triage", "retriever", "extractor", "verifier", "redline"]
    assert llm_calls == {
        "rule_0:Liability": 1,
        "rule_1:Confidentiality": 1,
        "rule_2:Indemnity": 2,  # 1 initial + 1 retry
        "rule_3:Termination": 1,  # permanent 400 -> no retry
    }
    by_id = {entry["rule_id"]: entry for entry in cov["rule_outcomes"]}
    assert by_id["rule_0:Liability"]["verified_findings_count"] == 1
    assert by_id["rule_1:Confidentiality"]["retrieval_mode"] == "bm25_fallback"
    assert by_id["rule_1:Confidentiality"]["fallback_used"] is True
    assert by_id["rule_1:Confidentiality"]["verified_findings_count"] == 1
    assert by_id["rule_2:Indemnity"]["error_category"] == "timeout"
    assert by_id["rule_2:Indemnity"]["retry_count"] == 1
    assert by_id["rule_3:Termination"]["error_category"] == "permanent_client_error"
    assert by_id["rule_3:Termination"]["retry_count"] == 0
    assert "DEGRADED RETRIEVAL" in terminal["report"]["executive_summary"]
    AuditReportResponse.model_validate(terminal["report"])

    await engine.dispose()
