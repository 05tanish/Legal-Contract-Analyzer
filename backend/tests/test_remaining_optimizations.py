from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from io import BytesIO
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import UploadFile
from starlette.requests import Request

from app.api.v1 import audit as audit_api
from app.api.v1 import contracts as contracts_api
from app.core.config import settings
from app.db.models import AuditReport, Base, Contract, IndexingJob, User
from app.schemas.audit import ExtractedFinding, GroupedExtractedFindings, GroupedRuleFinding
from app.services.agents.nodes.extractor import extractor_node
from app.services.agents.nodes.verifier import verifier_node
from app.services.ingestion.indexing_jobs import (
    cleanup_abandoned_temp_files,
    retry_or_fail_indexing_job,
)
from workers import indexing_worker


async def _factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'remaining.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def _guest_user(*_args, **_kwargs):
    return None


async def _cloudinary_off(*_args, **_kwargs):
    return None


def _upload_request(guest_id: str = "guest-session-dup") -> Request:
    return Request({
        "type": "http", "method": "POST", "path": "/upload",
        "headers": [(b"x-guest-session-id", guest_id.encode("ascii"))],
        "query_string": b"", "server": ("test", 80), "scheme": "http",
        "state": {"request_id": "req-upload"},
    })


@pytest.mark.asyncio
async def test_duplicate_inflight_upload_returns_existing_job_and_removes_temp_file(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(contracts_api, "get_current_user_optional", _guest_user)
    monkeypatch.setattr(contracts_api.cloudinary_service, "upload_document", _cloudinary_off)

    payload = b"%PDF-1.7\nduplicate upload content"
    async with factory() as db:
        first = await contracts_api.upload_contract(
            _upload_request(),
            UploadFile(filename="dup.pdf", file=BytesIO(payload)),
            None,
            db,
        )
        second = await contracts_api.upload_contract(
            _upload_request(),
            UploadFile(filename="dup.pdf", file=BytesIO(payload)),
            None,
            db,
        )
        assert second.id == first.id
        assert second.indexing_job_id == first.indexing_job_id
        contract_count = await db.scalar(select(func.count()).select_from(Contract))
        job_count = await db.scalar(select(func.count()).select_from(IndexingJob))
        assert contract_count == 1
        assert job_count == 1

    # Only the original persisted upload remains on disk.
    files = list(upload_dir.iterdir())
    assert len(files) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_cleanup_abandoned_temp_files_removes_only_stale_unreferenced_files(tmp_path):
    engine, factory = await _factory(tmp_path)
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    active_file = upload_dir / "active.pdf"
    recent_file = upload_dir / "recent.pdf"
    abandoned_file = upload_dir / "abandoned.pdf"
    for target in (active_file, recent_file, abandoned_file):
        target.write_bytes(b"%PDF-1.7")

    stale_ts = time.time() - 7200
    os.utime(abandoned_file, (stale_ts, stale_ts))
    os.utime(active_file, (stale_ts, stale_ts))

    async with factory() as db:
        db.add(Contract(
            id="c-active", filename="active.pdf", file_path=str(active_file),
            file_hash="a" * 64, file_size_bytes=8, status="PROCESSING",
        ))
        await db.commit()
        removed = await cleanup_abandoned_temp_files(db, str(upload_dir), older_than_seconds=300)

    assert removed == 1
    assert active_file.exists()
    assert recent_file.exists()
    assert not abandoned_file.exists()
    await engine.dispose()


@pytest.mark.asyncio
async def test_parse_contract_file_removes_temporary_cloudinary_download(tmp_path, monkeypatch):
    downloaded = tmp_path / "remote_cloud.pdf"
    downloaded.write_bytes(b"%PDF-1.7")

    async def fake_download(_public_id: str, dest: str) -> bool:
        with open(dest, "wb") as handle:
            handle.write(b"%PDF-1.7")
        return True

    def fake_extract(_path: str, _request_id: str = "", **_kwargs):
        return {"total_pages": 1, "pages": [{"page_number": 1, "content": "Clause 1."}]}

    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    from app.services.ingestion.parser import DocumentParser
    monkeypatch.setattr(contracts_api.cloudinary_service, "download_file", fake_download)
    monkeypatch.setattr(DocumentParser, "parse_pdf", staticmethod(fake_extract))

    contract = Contract(
        id="cloud-1", filename="cloud.pdf",
        file_path=str(tmp_path / "missing_local.pdf"),
        cloudinary_url="https://res.cloudinary.com/demo/raw/upload/cloud.pdf",
        cloudinary_public_id="public-1",
    )
    parsed = await contracts_api._parse_contract_file(contract, "req-cloud")
    assert parsed["total_pages"] == 1
    assert list(upload_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_worker_index_verification_failure_retries_and_never_marks_ready(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    monkeypatch.setattr(indexing_worker, "AsyncSessionLocal", factory)
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid-key")
    async def fake_batch_embeddings(texts, request_id=None):
        return [[0.1] * settings.EMBEDDING_DIMENSIONS for _ in texts]

    monkeypatch.setattr(contracts_api.embedding_service, "get_batch_embeddings", fake_batch_embeddings)
    monkeypatch.setattr(contracts_api.qdrant_service, "assert_embedding_fingerprint", lambda *_a, **_kw: None)
    monkeypatch.setattr(contracts_api.qdrant_service, "upsert_chunks", lambda pts, *_a, **_kw: len(pts))
    monkeypatch.setattr(contracts_api.qdrant_service, "reconcile_contract_points", lambda *_a, **_kw: 0)
    monkeypatch.setattr(contracts_api.qdrant_service, "delete_contract_points", lambda *_a, **_kw: True)

    async def parse_file(_contract, _request_id):
        return {"total_pages": 1, "pages": [{"page_number": 1, "content": "Supplier shall indemnify Buyer for breach."}]}

    monkeypatch.setattr(contracts_api, "_parse_contract_file", parse_file)
    async with factory() as db:
        contract = Contract(
            id="c-verify-fail", filename="contract.pdf", file_path="/tmp/c.pdf",
            file_hash="b" * 64, file_size_bytes=20, status="PROCESSING",
        )
        job = IndexingJob(
            id="j-verify-fail", contract_id=contract.id, status="PENDING",
            available_at=datetime.utcnow(), max_attempts=2,
        )
        db.add_all([contract, job])
        await db.commit()

    # Attempt 1 fails verification -> RETRY_WAIT + PROCESSING (never FAILED prematurely or READY)
    assert await indexing_worker.process_next_indexing_job("worker-v1")
    async with factory() as db:
        c = await db.get(Contract, "c-verify-fail")
        j = await db.get(IndexingJob, "j-verify-fail")
        assert c.status == "PROCESSING"
        assert j.status == "RETRY_WAIT"
        assert j.last_error == "qdrant_index_verification"
        j.available_at = datetime.utcnow() - timedelta(seconds=1)
        await db.commit()

    # Attempt 2 exhausts max_attempts -> terminal FAILED on both contract and job
    assert await indexing_worker.process_next_indexing_job("worker-v2")
    async with factory() as db:
        c = await db.get(Contract, "c-verify-fail")
        j = await db.get(IndexingJob, "j-verify-fail")
        assert c.status == "FAILED"
        assert j.status == "FAILED"
    await engine.dispose()


@pytest.mark.asyncio
async def test_audit_rejected_when_contract_not_ready(tmp_path):
    engine, factory = await _factory(tmp_path)
    async with factory() as db:
        user = User(id="user-1", email="user@example.com")
        contract = Contract(
            id="c-not-ready", filename="pending.pdf", file_path="/tmp/p.pdf",
            file_hash="c" * 64, file_size_bytes=10, user_id="user-1", status="PROCESSING",
        )
        db.add_all([user, contract])
        await db.commit()

        request = Request({
            "type": "http", "method": "POST", "path": "/audit/c-not-ready",
            "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http",
        })
        async def _req_user(*_a, **_kw):
            return user

        with patch.object(audit_api, "get_current_user_required", side_effect=_req_user):
            with pytest.raises(HTTPException) as exc:
                await audit_api._authorize_audit_request("c-not-ready", request, db, auth=None, require_user=True)
            assert exc.value.status_code == 409
            count = await db.scalar(select(func.count()).select_from(AuditReport))
            assert count == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_audit_lease_exclusivity_and_renewal(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    monkeypatch.setattr(audit_api, "AsyncSessionLocal", factory)
    audit_api._contract_audit_locks.clear()

    async with factory() as db:
        db.add(Contract(
            id="c-conc-audit", filename="c.pdf", file_path="/tmp/c.pdf",
            file_hash="d" * 64, file_size_bytes=10, status="READY",
        ))
        await db.commit()

    async with factory() as db_a, factory() as db_b:
        claimed_a = await audit_api._claim_audit_lease(db_a, "c-conc-audit", "owner-a")
        claimed_b = await audit_api._claim_audit_lease(db_b, "c-conc-audit", "owner-b")
        assert claimed_a is True
        assert claimed_b is False

    # Concurrent _audit_execution_guard rejects second caller immediately while leased
    async def _guard_attempt():
        async with factory() as db:
            async with audit_api._audit_execution_guard("c-conc-audit", db) as owner:
                return owner

    results = await asyncio.gather(_guard_attempt(), _guard_attempt(), return_exceptions=True)
    assert any(isinstance(r, HTTPException) and r.status_code == 409 for r in results)

    # Renewal loop extends lease for owner-a without sleeping 10s
    async with factory() as db:
        contract = await db.get(Contract, "c-conc-audit")
        contract.audit_lease_expires_at = datetime.utcnow() + timedelta(seconds=5)
        old_exp = contract.audit_lease_expires_at
        await db.commit()

    stopped = asyncio.Event()
    ticks = 0

    async def fast_wait_for(awaitable, timeout=None):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            if hasattr(awaitable, "close"):
                awaitable.close()
            raise TimeoutError()
        stopped.set()
        return await awaitable

    monkeypatch.setattr(audit_api.asyncio, "wait_for", fast_wait_for)
    await audit_api._renew_audit_lease("c-conc-audit", "owner-a", stopped, "audit-renew-test")
    async with factory() as db:
        refreshed = await db.get(Contract, "c-conc-audit")
        assert refreshed.audit_lease_expires_at > old_exp

    await audit_api._release_audit_lease("c-conc-audit", "owner-a")
    async with factory() as db_b2:
        assert await audit_api._claim_audit_lease(db_b2, "c-conc-audit", "owner-b") is True
    await audit_api._release_audit_lease("c-conc-audit", "owner-b")
    await engine.dispose()


@pytest.mark.asyncio
async def test_grouped_extraction_reduces_calls_and_falls_back_per_rule(monkeypatch):
    shared_chunk = {
        "id": "ch-1", "page_number": 2, "section_title": "Section 7 Liability",
        "content": "Supplier liability shall not exceed 12 months fees.",
        "parent_full_text": ("A" * 500) + " Supplier liability shall not exceed 12 months fees. " + ("B" * 500),
    }
    state = {
        "request_id": "req-group", "audit_id": "aud-group",
        "playbook_rules": [
            {"category": "Cap of Liability", "standard_requirement": "Require 12m cap", "severity_if_violated": "HIGH"},
            {"category": "Indemnity Carveout", "standard_requirement": "Check carveouts", "severity_if_violated": "MEDIUM"},
            {"category": "Consequential Waiver", "standard_requirement": "Check waiver", "severity_if_violated": "MEDIUM"},
        ],
        "retrieval_rule_outcomes": [
            {"rule_id": "rule_0:Cap of Liability", "category": "Cap of Liability", "status": "SUCCESS", "chunks": [shared_chunk]},
            {"rule_id": "rule_1:Indemnity Carveout", "category": "Indemnity Carveout", "status": "SUCCESS", "chunks": [shared_chunk]},
            {"rule_id": "rule_2:Consequential Waiver", "category": "Consequential Waiver", "status": "SUCCESS", "chunks": [shared_chunk]},
        ],
    }

    calls = []

    async def fake_create(*, response_model, messages, **kwargs):
        calls.append(response_model.__name__)
        payload = json.loads(messages[-1]["content"])
        if response_model is GroupedExtractedFindings:
            # Verify bounded parent context trimming applied
            excerpt = payload["contract_excerpts"][0]
            assert len(excerpt.get("context_before", "")) <= settings.EXTRACTION_CONTEXT_WINDOW_CHARS
            # Return ONLY rule_0 so rule_1 triggers isolated per-rule fallback
            return GroupedExtractedFindings(findings=[
                GroupedRuleFinding(
                    rule_id="rule_0:Cap of Liability",
                    finding=ExtractedFinding(
                        clause_category="Cap of Liability", severity="ACCEPTABLE",
                        original_text="Supplier liability shall not exceed 12 months fees.",
                        page_number=2, playbook_rule="Require 12m cap",
                        deviation_explanation="Compliant", proposed_redline="None",
                        confidence_score=0.95,
                    ),
                )
            ])
        rule_spec = payload["rule"]
        return ExtractedFinding(
            clause_category=rule_spec["category"], severity="HIGH",
            original_text="Supplier liability shall not exceed 12 months fees.",
            page_number=2, playbook_rule=rule_spec["standard_requirement"],
            deviation_explanation="Missing carveout", proposed_redline="Add carveout",
            confidence_score=0.9,
        )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    monkeypatch.setattr(settings, "EXTRACTION_GROUP_SIZE", 2)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid-key")
    monkeypatch.setattr("app.services.agents.nodes.extractor.llm_router.get_structured_client",
                        lambda: (fake_client, "mock-model"))

    result = await extractor_node(state)
    # 3 rules with identical chunk split into 2 groups ([rule_0, rule_1] grouped + [rule_2] singleton),
    # and missing rule_1 falls back to per-rule ExtractedFinding -> 1 grouped + 2 per-rule calls.
    cov = result["audit_coverage"]
    assert cov["grouped_calls"] == 1
    assert cov["fallback_calls"] == 1
    assert cov["llm_calls"] == 3
    assert cov["successfully_extracted_rules"] == 3
    assert cov["complete"] is True


@pytest.mark.asyncio
async def test_extractor_skips_retries_on_permanent_400_retries_429_and_propagates_cancel(monkeypatch):
    class Permanent400(Exception):
        status_code = 400

    class RateLimit429(Exception):
        status_code = 429

    chunk = {"id": "c1", "page_number": 1, "section_title": "S1", "content": "Liability text."}
    base_state = {
        "request_id": "req-err", "audit_id": "aud-err",
        "playbook_rules": [{"category": "R1", "standard_requirement": "Req", "severity_if_violated": "HIGH"}],
        "retrieval_rule_outcomes": [{"rule_id": "rule_0:R1", "category": "R1", "status": "SUCCESS", "chunks": [chunk]}],
    }

    attempts = 0

    async def fail_400(**_kw):
        nonlocal attempts
        attempts += 1
        raise Permanent400("bad schema")

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fail_400)))
    monkeypatch.setattr(settings, "EXTRACTION_GROUP_SIZE", 1)
    monkeypatch.setattr(settings, "EXTRACTION_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid-key")
    monkeypatch.setattr("app.services.agents.nodes.extractor.llm_router.get_structured_client",
                        lambda: (fake_client, "mock-model"))

    out_400 = await extractor_node(base_state)
    assert attempts == 1
    assert out_400["audit_coverage"]["failed_rules"] == 1

    # Now verify 429 retries up to max_retries + 1 and succeeds on attempt 2
    attempts = 0

    async def rate_limit_then_ok(**_kw):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RateLimit429("slow down")
        return ExtractedFinding(
            clause_category="R1", severity="HIGH", original_text="Liability text.",
            page_number=1, playbook_rule="Req",
            deviation_explanation="Risk", proposed_redline="Cap liability", confidence_score=0.9,
        )

    fake_client_429 = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=rate_limit_then_ok)))
    monkeypatch.setattr("app.services.agents.nodes.extractor.llm_router.get_structured_client",
                        lambda: (fake_client_429, "mock-model"))
    out_429 = await extractor_node(base_state)
    assert attempts == 2
    assert out_429["audit_coverage"]["complete"] is True

    # Cancellation propagates out rather than turning into EXTRACTION_FAILED
    async def cancelled(**_kw):
        raise asyncio.CancelledError()

    fake_cancel = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=cancelled)))
    monkeypatch.setattr("app.services.agents.nodes.extractor.llm_router.get_structured_client",
                        lambda: (fake_cancel, "mock-model"))
    with pytest.raises(asyncio.CancelledError):
        await extractor_node(base_state)


@pytest.mark.asyncio
async def test_verifier_edge_cases_unicode_overlaps_boundaries_repeated_and_invalid_pages():
    state = {
        "request_id": "req-ver", "audit_id": "aud-ver", "total_pages": 2,
        "all_chunks": [
            # Page 1: overlapping child chunks only (no parents) + soft hyphen + curly quotes
            {"page_number": 1, "chunk_index": 0, "is_parent": False,
             "content": "Supplier\u2019s total liabil-\nity under “Section 1” applies only"},
            {"page_number": 1, "chunk_index": 1, "is_parent": False,
             "content": "applies only to direct damages\u00ad arising hereunder."},
            # Page 2: repeated quote on page 2
            {"page_number": 2, "chunk_index": 2, "is_parent": True,
             "content": "Termination requires 30 days prior written notice."},
        ],
        "extracted_findings": [
            # 1. Normalized unicode + soft-hyphen + overlap across child chunks on page 1
            {"clause_category": "Liability", "severity": "HIGH", "page_number": 1,
             "original_text": 'Supplier\'s total liability under "Section 1" applies only to direct damages arising hereunder.'},
            # 2. Repeated exact quote on page 2 (first finding on page 2)
            {"clause_category": "Termination A", "severity": "MEDIUM", "page_number": 2,
             "original_text": "Termination requires 30 days prior written notice."},
            # 3. Wrong page boundary citation (quote is on page 2, finding claims page 1)
            {"clause_category": "Termination Wrong Page", "severity": "HIGH", "page_number": 1,
             "original_text": "Termination requires 30 days prior written notice."},
            # 4. Out-of-range page number
            {"clause_category": "Invalid Page", "severity": "HIGH", "page_number": 9,
             "original_text": "Termination requires 30 days prior written notice."},
        ],
    }

    verified = (await verifier_node(state))["verified_findings"]
    assert verified[0]["verification_status"] == "VERIFIED_NORMALIZED"
    assert verified[0]["is_verified"] is True

    assert verified[1]["verification_status"] == "VERIFIED_EXACT"
    assert verified[1]["is_verified"] is True

    assert verified[2]["verification_status"] == "INVALID_PAGE"
    assert verified[2]["verification_method"] == "quote_found_on_different_page"
    assert verified[2]["document_match_pages"] == [2]
    assert verified[2]["is_verified"] is False

    assert verified[3]["verification_status"] == "INVALID_PAGE"
    assert verified[3]["verification_method"] == "page_not_present_in_contract"
    assert verified[3]["is_verified"] is False


@pytest.mark.asyncio
async def test_sse_stream_deduplicates_progress_embeds_report_and_releases_lease_on_disconnect(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    monkeypatch.setattr(audit_api, "AsyncSessionLocal", factory)
    audit_api._contract_audit_locks.clear()

    async with factory() as db:
        user = User(id="sse-user", email="sse@example.com")
        contract = Contract(
            id="c-sse", filename="c.pdf", file_path="/tmp/c.pdf",
            file_hash="e" * 64, file_size_bytes=10, user_id="sse-user",
            total_pages=1, status="READY",
        )
        db.add_all([user, contract])
        await db.commit()

        async def fake_execute(c, req_id, aud_id, session, emit, lease_owner=None):
            await emit({"status": "EXTRACTOR", "progress": 50, "message": "Step 1"})
            await emit({"status": "EXTRACTOR", "progress": 50, "message": "Step 1"})  # Duplicate
            await emit({"status": "VERIFIER", "progress": 80, "message": "Verifying"})
            return SimpleNamespace(
                id=aud_id, contract_id=c.id, playbook_id=None,
                overall_risk_score=10.0, potential_risk_score=10.0, potential_risk_count=0,
                risk_level="LOW", executive_summary="Clean", status="COMPLETED",
                review_complete=True, latency_ms=12.3, cost_usd=None,
                created_at=datetime.utcnow(), findings=[], coverage={},
            )

        monkeypatch.setattr(audit_api, "get_current_user_required", lambda *_a, **_kw: asyncio.sleep(0, result=user))
        monkeypatch.setattr(audit_api, "_execute_audit", fake_execute)

        request = Request({
            "type": "http", "method": "GET", "path": "/audit/c-sse/stream",
            "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http",
            "state": {"request_id": "req-sse"},
        })
        response = await audit_api.stream_contract_audit("c-sse", request, None, db)
        frames = []
        async for chunk in response.body_iterator:
            if chunk.startswith("data: "):
                frames.append(json.loads(chunk[6:].strip()))

        statuses = [(f["status"], f.get("progress")) for f in frames]
        assert statuses == [("STARTING", 0), ("EXTRACTOR", 50), ("VERIFIER", 80), ("COMPLETED", 100)]
        assert frames[-1]["report"]["id"] == frames[-1]["audit_id"]

    # Verify disconnect cleans up lease immediately
    async with factory() as db:
        user = await db.get(User, "sse-user")
        released_event = asyncio.Event()

        async def slow_execute(c, req_id, aud_id, session, emit, lease_owner=None):
            await emit({"status": "EXTRACTOR", "progress": 40, "message": "Working"})
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                released_event.set()
                raise

        monkeypatch.setattr(audit_api, "get_current_user_required", lambda *_a, **_kw: asyncio.sleep(0, result=user))
        monkeypatch.setattr(audit_api, "_execute_audit", slow_execute)
        req2 = Request({
            "type": "http", "method": "GET", "path": "/audit/c-sse/stream",
            "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http",
            "state": {"request_id": "req-sse-dc"},
        })
        resp2 = await audit_api.stream_contract_audit("c-sse", req2, None, db)
        gen = resp2.body_iterator
        first = await gen.__anext__()
        assert "STARTING" in first
        second = await gen.__anext__()
        assert "EXTRACTOR" in second
        await gen.aclose()
        assert released_event.is_set()

    async with factory() as db:
        final_contract = await db.get(Contract, "c-sse")
        assert final_contract.audit_lease_owner is None

    await engine.dispose()


def test_qdrant_service_coerces_float_timeout_to_int(monkeypatch):
    from app.services.vector_store import qdrant_client as qc_mod

    observed_timeouts = []

    class DummyClient:
        def __init__(self, *args, timeout=None, **kwargs):
            observed_timeouts.append(("init", timeout))

        def get_collections(self):
            return SimpleNamespace(collections=[
                SimpleNamespace(name=settings.QDRANT_COLLECTION_NAME),
                SimpleNamespace(name=settings.QDRANT_LEGAL_COLLECTION_NAME),
            ])

        def get_collection(self, collection_name):
            return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(
                vectors=SimpleNamespace(size=settings.EMBEDDING_DIMENSIONS, distance="Cosine")
            )))

        def retrieve(self, *, timeout=None, **_kwargs):
            observed_timeouts.append(("retrieve", timeout))
            return [SimpleNamespace(payload={"embedding_fingerprint": qc_mod.embedding_space_fingerprint()})]

    monkeypatch.setattr(settings, "QDRANT_URL", "https://example-qdrant.cloud")
    monkeypatch.setattr(settings, "QDRANT_API_KEY", "test-key")
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid-key")
    monkeypatch.setattr(settings, "QDRANT_OPERATION_TIMEOUT_SECONDS", 10.0)
    monkeypatch.setattr(qc_mod, "QdrantClient", DummyClient)

    qc_mod.QdrantService()
    assert observed_timeouts
    for label, timeout_val in observed_timeouts:
        assert type(timeout_val) is int, f"{label} timeout must be int, got {type(timeout_val)}"
        assert int(str(timeout_val)) == 10


def test_qdrant_fingerprint_check_handles_concurrent_marker_write(monkeypatch):
    from app.services.vector_store import qdrant_client as qc_mod

    retrieve_calls = 0

    class RacingClient:
        def __init__(self, *args, **kwargs):
            pass

        def get_collections(self):
            return SimpleNamespace(collections=[
                SimpleNamespace(name=settings.QDRANT_COLLECTION_NAME),
                SimpleNamespace(name=settings.QDRANT_LEGAL_COLLECTION_NAME),
            ])

        def get_collection(self, collection_name):
            return SimpleNamespace(config=SimpleNamespace(params=SimpleNamespace(
                vectors=SimpleNamespace(size=settings.EMBEDDING_DIMENSIONS, distance="Cosine")
            )))

        def retrieve(self, **_kwargs):
            nonlocal retrieve_calls
            retrieve_calls += 1
            # First retrieve for legal_contracts misses while sibling process writes marker;
            # re-check immediately after count() finds the newly written marker.
            if retrieve_calls == 1:
                return []
            return [SimpleNamespace(payload={"embedding_fingerprint": qc_mod.embedding_space_fingerprint()})]

        def count(self, **_kwargs):
            return SimpleNamespace(count=1)

    monkeypatch.setattr(settings, "QDRANT_URL", "https://example-qdrant.cloud")
    monkeypatch.setattr(settings, "QDRANT_API_KEY", "test-key")
    monkeypatch.setattr(settings, "QDRANT_EXPECTED_EMBEDDING_FINGERPRINT", "")
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid-key")
    monkeypatch.setattr(qc_mod, "QdrantClient", RacingClient)

    qc_mod.QdrantService()
    assert retrieve_calls == 3
