from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import fitz
import pytest

from app.core.config import settings
from app.services.embedding import embedder
from app.services.ingestion.chunker import HierarchicalChunker
from app.services.ingestion.parser import DocumentParser
from app.services.storage.cloudinary_service import CloudinaryService
from app.services.vector_store.qdrant_client import QdrantService


@pytest.mark.asyncio
async def test_openai_embeddings_batches_deduplicates_and_preserves_order(monkeypatch):
    calls: list[list[str]] = []
    in_flight = 0
    max_in_flight = 0

    async def fake_create(*, input, model, dimensions, timeout):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        calls.append(list(input))
        await asyncio.sleep(0.02)
        in_flight -= 1
        data = [
            SimpleNamespace(index=i, embedding=[float(len(t)), float(dimensions)])
            for i, t in enumerate(input)
        ]
        return SimpleNamespace(data=data)

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "EMBEDDING_BATCH_SIZE", 2)
    monkeypatch.setattr(settings, "EMBEDDING_MAX_CONCURRENCY", 2)
    monkeypatch.setattr(embedder.llm_router, "_openai_client",
                        SimpleNamespace(embeddings=SimpleNamespace(create=fake_create)))
    monkeypatch.setattr(embedder.embedding_service, "active_fingerprint", None)

    texts = ["a", "bb", "a", "ccc", "dddd", "bb", "eeeee"]
    vectors = await embedder._openai_embeddings(texts, request_id="req-batch")

    assert vectors == [[float(len(t)), 2.0] for t in texts]
    # 5 unique texts with batch_size=2 -> 3 batches (not 7 items!)
    assert [len(c) for c in calls] == [2, 2, 1]
    assert max_in_flight <= 2


@pytest.mark.asyncio
async def test_openai_embeddings_fails_fast_on_insufficient_quota_and_retries_transient_429(monkeypatch):
    class Quota429(Exception):
        status_code = 429
        code = "insufficient_quota"

    class Transient429(Exception):
        status_code = 429

    attempts = 0

    async def fail_quota(**_kw):
        nonlocal attempts
        attempts += 1
        raise Quota429("You have no credits remaining.")

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "EMBEDDING_MAX_RETRIES", 2)
    monkeypatch.setattr(embedder.llm_router, "_openai_client",
                        SimpleNamespace(embeddings=SimpleNamespace(create=fail_quota)))
    monkeypatch.setattr(embedder.embedding_service, "active_fingerprint", None)

    with pytest.raises(embedder.EmbeddingProviderError, match="quota exhausted"):
        await embedder._openai_embeddings(["clause"], request_id="req-quota")
    assert attempts == 1

    attempts = 0

    async def transient_then_ok(**_kw):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise Transient429("rate limit")
        return SimpleNamespace(data=[SimpleNamespace(index=0, embedding=[0.1, 0.9])])

    monkeypatch.setattr(embedder.llm_router, "_openai_client",
                        SimpleNamespace(embeddings=SimpleNamespace(create=transient_then_ok)))
    out = await embedder._openai_embeddings(["clause"], request_id="req-429")
    assert attempts == 2
    assert out == [[0.1, 0.9]]


def test_qdrant_reconcile_skips_scroll_when_verified_count_matches():
    svc = QdrantService.__new__(QdrantService)
    svc.contract_collection = "contracts_test"
    svc.client = MagicMock()
    svc.client.count.return_value = SimpleNamespace(count=2)

    kept = svc.reconcile_contract_points("c1", {"p1", "p2"}, verified_keep_ids=True)
    assert kept == 2
    svc.client.count.assert_called_once()
    svc.client.scroll.assert_not_called()

    # If count differs (stale points exist), scroll + delete still execute.
    svc.client.count.return_value = SimpleNamespace(count=3)
    svc.client.scroll.return_value = (
        [SimpleNamespace(id="p1"), SimpleNamespace(id="p2"), SimpleNamespace(id="stale")],
        None,
    )
    svc.client.retrieve.return_value = []
    assert svc.reconcile_contract_points("c1", {"p1", "p2"}, verified_keep_ids=True) == 2
    svc.client.scroll.assert_called_once()
    svc.client.delete.assert_called_once()


def test_parser_skips_redundant_hash_when_compute_hash_false(tmp_path):
    pdf_path = tmp_path / "nohash.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_textbox(fitz.Rect(50, 50, 550, 760), "Section 1. Confidentiality applies.", fontsize=11)
    doc.save(str(pdf_path))
    doc.close()

    parsed = DocumentParser.parse_pdf(str(pdf_path), "req-nohash", compute_hash=False)
    assert parsed["total_pages"] == 1
    assert parsed["file_hash"] == ""
    assert "Confidentiality" in parsed["pages"][0]["content"]


def test_chunker_produces_deterministic_parent_child_chunks():
    pages = [{"page_number": 1, "content": "Section 1. Liability\n\n" + ("word " * 250)}]
    c1 = HierarchicalChunker().chunk_document("contract-det", pages)
    c2 = HierarchicalChunker().chunk_document("contract-det", pages)
    assert [x["id"] for x in c1] == [x["id"] for x in c2]
    assert sum(x["is_parent"] for x in c1) == 1
    assert sum(not x["is_parent"] for x in c1) >= 2


@pytest.mark.asyncio
async def test_cloudinary_download_streams_bytes_to_disk(tmp_path, monkeypatch):
    class FakeResponse:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def aiter_bytes(self, chunk_size=1024):
            yield b"%PDF-1.7\n"
            yield b"streamed body"

    class FakeClient:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        def stream(self, method, url):
            assert method == "GET"
            return FakeResponse()

    import importlib
    cs_mod = importlib.import_module("app.services.storage.cloudinary_service")
    monkeypatch.setattr(cs_mod.httpx, "AsyncClient", FakeClient)

    dest = tmp_path / "streamed.pdf"
    ok = await CloudinaryService().download_file("https://example.com/a.pdf", str(dest))
    assert ok is True
    assert dest.read_bytes() == b"%PDF-1.7\nstreamed body"


@pytest.mark.asyncio
async def test_openai_embeddings_timeout_retries_bounded_then_fails(monkeypatch):
    attempts = 0

    async def always_timeout(**_kw):
        nonlocal attempts
        attempts += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid")
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "EMBEDDING_MAX_RETRIES", 1)
    monkeypatch.setattr(embedder.llm_router, "_openai_client",
                        SimpleNamespace(embeddings=SimpleNamespace(create=always_timeout)))
    monkeypatch.setattr(embedder.embedding_service, "active_fingerprint", None)

    with pytest.raises(embedder.EmbeddingProviderError, match="timed out"):
        await embedder._openai_embeddings(["clause"], request_id="req-timeout")
    assert attempts == 2


@pytest.mark.asyncio
async def test_worker_qdrant_unavailable_retries_then_fails_never_ready(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.api.v1 import contracts as contracts_api
    from app.db.models import Base, Contract, IndexingJob
    from app.services.vector_store.qdrant_client import QdrantIndexingError
    from workers import indexing_worker

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'qdrant_down.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    monkeypatch.setattr(indexing_worker, "AsyncSessionLocal", factory)
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid")

    async def fake_batch(texts, request_id=None):
        return [[0.2] * settings.EMBEDDING_DIMENSIONS for _ in texts]

    def fail_qdrant(*_a, **_kw):
        raise QdrantIndexingError("Qdrant unreachable")

    async def parse_file(_contract, _request_id):
        return {"total_pages": 1, "pages": [{"page_number": 1, "content": "Supplier indemnifies Buyer."}]}

    monkeypatch.setattr(contracts_api.embedding_service, "get_batch_embeddings", fake_batch)
    monkeypatch.setattr(contracts_api.qdrant_service, "assert_embedding_fingerprint", lambda *_a, **_kw: None)
    monkeypatch.setattr(contracts_api.qdrant_service, "upsert_chunks", fail_qdrant)
    monkeypatch.setattr(contracts_api, "_parse_contract_file", parse_file)

    async with factory() as db:
        db.add(Contract(
            id="c-qdown", filename="c.pdf", file_path="/tmp/c.pdf",
            file_hash="d" * 64, file_size_bytes=20, status="PROCESSING",
        ))
        db.add(IndexingJob(
            id="j-qdown", contract_id="c-qdown", status="PENDING",
            available_at=datetime.utcnow(), max_attempts=2,
        ))
        await db.commit()

    assert await indexing_worker.process_next_indexing_job("worker-q1")
    async with factory() as db:
        c = await db.get(Contract, "c-qdown")
        j = await db.get(IndexingJob, "j-qdown")
        assert c.status == "PROCESSING"
        assert j.status == "RETRY_WAIT"
        assert j.last_error == "qdrant_upsert"
        j.available_at = datetime.utcnow() - timedelta(seconds=1)
        await db.commit()

    assert await indexing_worker.process_next_indexing_job("worker-q2")
    async with factory() as db:
        c = await db.get(Contract, "c-qdown")
        j = await db.get(IndexingJob, "j-qdown")
        assert c.status == "FAILED"
        assert j.status == "FAILED"
    await engine.dispose()


@pytest.mark.asyncio
async def test_worker_throttles_idle_maintenance(tmp_path, monkeypatch):
    import signal
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.db.models import Base
    from workers import indexing_worker

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'maint.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    monkeypatch.setattr(indexing_worker, "AsyncSessionLocal", factory)
    monkeypatch.setattr(indexing_worker, "init_db", lambda: asyncio.sleep(0))
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.setattr(settings, "INDEXING_MAINTENANCE_INTERVAL_SECONDS", 60.0)
    monkeypatch.setattr(settings, "INDEXING_WORKER_POLL_SECONDS", 0.25)

    recover_calls = 0
    cleanup_calls = 0
    claim_calls = 0

    async def fake_recover(*_a, **_kw):
        nonlocal recover_calls
        recover_calls += 1
        return 0

    async def fake_cleanup(*_a, **_kw):
        nonlocal cleanup_calls
        cleanup_calls += 1
        return 0

    async def fake_process(_worker_id):
        nonlocal claim_calls
        claim_calls += 1
        if claim_calls >= 3:
            raise asyncio.CancelledError()
        return False

    monkeypatch.setattr(indexing_worker, "recover_orphaned_uploads", fake_recover)
    monkeypatch.setattr(indexing_worker, "cleanup_abandoned_temp_files", fake_cleanup)
    monkeypatch.setattr(indexing_worker, "process_next_indexing_job", fake_process)
    monkeypatch.setattr(signal, "signal", lambda *_a, **_kw: None)

    await indexing_worker.run_worker()
    assert claim_calls == 3
    assert recover_calls == 1
    assert cleanup_calls == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_ensure_postgres_columns_skips_alter_when_schema_complete_and_alters_only_missing():
    from app.db import session as db_session

    executed: list[str] = []

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class FakeConn:
        def __init__(self, rows):
            self._rows = rows

        async def execute(self, stmt):
            sql = str(stmt)
            executed.append(sql)
            if "information_schema.columns" in sql:
                return FakeResult(self._rows)
            return FakeResult([])

    all_rows = [
        (tbl, col)
        for tbl, cols in db_session._REQUIRED_MIGRATION_COLUMNS.items()
        for col, _ddl in cols
    ]
    altered = await db_session._ensure_postgres_columns(FakeConn(all_rows))
    assert altered == []
    assert len(executed) == 1
    assert "information_schema.columns" in executed[0]

    executed.clear()
    missing_one = [row for row in all_rows if row != ("risk_findings", "analysis_method")]
    altered = await db_session._ensure_postgres_columns(FakeConn(missing_one))
    assert altered == ["risk_findings"]
    assert len(executed) == 2
    assert executed[1].startswith("ALTER TABLE risk_findings ADD COLUMN IF NOT EXISTS analysis_method")


@pytest.mark.asyncio
async def test_get_contract_skips_chunk_count_while_processing_and_avoids_dup_auth(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from starlette.requests import Request
    from app.api.v1 import contracts as contracts_api
    from app.db.models import Base, Contract

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'poll.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)

    async with factory() as db:
        db.add(Contract(
            id="c-poll", filename="poll.pdf", file_path="/tmp/poll.pdf",
            file_hash="e" * 64, file_size_bytes=10, status="PROCESSING",
            is_guest=True, guest_session_id="guest-poll-session",
        ))
        await db.commit()

    req = Request({
        "type": "http", "method": "GET", "path": "/c-poll",
        "headers": [(b"x-guest-session-id", b"guest-poll-session")],
        "query_string": b"", "server": ("test", 80), "scheme": "http",
    })
    queries: list[str] = []

    async with factory() as db:
        orig_scalar = db.scalar

        async def spy_scalar(stmt, *a, **kw):
            queries.append(str(stmt))
            return await orig_scalar(stmt, *a, **kw)

        db.scalar = spy_scalar
        resp = await contracts_api.get_contract("c-poll", req, None, db)
        assert resp.status == "PROCESSING"
        assert resp.chunks_count == 0
        assert queries == []
    await engine.dispose()
