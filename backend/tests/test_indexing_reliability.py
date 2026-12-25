from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid
import asyncio

import pytest

from app.core.config import settings
from app.api.v1 import contracts as contracts_api
from app.api.v1 import audit as audit_api
from app.db.models import Contract
from app.services.embedding import embedder
from app.services.embedding.embedder import EmbeddingProviderError, embedding_space_fingerprint
from app.services.ingestion.chunker import HierarchicalChunker
from app.services.vector_store import qdrant_client
from app.services.vector_store.qdrant_client import QdrantIndexingError, QdrantService


def _qdrant_service(fake_client):
    service = QdrantService.__new__(QdrantService)
    service.client = fake_client
    service.contract_collection = "contracts_test"
    service.legal_collection = "legal_test"
    service._production = False
    fingerprint = embedding_space_fingerprint()
    service._embedding_fingerprints = {"contracts_test": fingerprint, "legal_test": fingerprint}
    return service


def _configure_openai_embedding(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "EMBEDDING_MODEL_VERSION", "test-model-v1")
    monkeypatch.setattr(embedder.embedding_service, "active_provider", None)
    monkeypatch.setattr(embedder.embedding_service, "active_model", None)
    monkeypatch.setattr(embedder.embedding_service, "active_fingerprint", None)


def _point(point_id, contract_id="contract-1", vector=None):
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_DNS, point_id)),
        "contract_id": contract_id,
        "page_number": 1,
        "content": f"chunk {point_id}",
        "vector": vector if vector is not None else [0.1, 0.2],
    }


def test_chunk_ids_are_stable_for_retry():
    pages = [{"page_number": 1, "content": "Liability language that needs indexing."}]
    chunker = HierarchicalChunker()
    first = chunker.chunk_document("contract-1", pages)
    second = chunker.chunk_document("contract-1", pages)
    assert [item["id"] for item in first] == [item["id"] for item in second]


def test_qdrant_batch_retries_transient_failure_and_verifies_ids(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "QDRANT_UPSERT_BATCH_SIZE", 10)
    monkeypatch.setattr(settings, "QDRANT_MAX_RETRIES", 1)
    client = MagicMock()
    calls = {"upsert": 0}

    def upsert(**kwargs):
        calls["upsert"] += 1
        if calls["upsert"] == 1:
            raise TimeoutError("transient timeout")
        for item in kwargs["points"]:
            client.stored[item.id] = item
        return SimpleNamespace(status="completed")

    client.stored = {}
    client.upsert.side_effect = upsert
    client.retrieve.side_effect = lambda **kwargs: [client.stored[item] for item in kwargs["ids"] if item in client.stored]
    monkeypatch.setattr(qdrant_client.time, "sleep", lambda _seconds: None)

    count = _qdrant_service(client).upsert_chunks([_point("p1"), _point("p2")], "request-1")
    assert count == 2
    assert calls["upsert"] == 2
    assert {p.payload["contract_id"] for p in client.stored.values()} == {"contract-1"}


def test_qdrant_rejects_bad_dimensions_before_network_call(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 3)
    client = MagicMock()
    with pytest.raises(ValueError, match="configured dimension"):
        _qdrant_service(client).upsert_chunks([_point("p1")])
    client.upsert.assert_not_called()


def test_qdrant_partial_batch_failure_is_explicit_and_retry_is_idempotent(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "QDRANT_UPSERT_BATCH_SIZE", 2)
    monkeypatch.setattr(settings, "QDRANT_MAX_RETRIES", 0)
    client = MagicMock()
    client.stored = {}
    calls = {"upsert": 0}

    def upsert(**kwargs):
        calls["upsert"] += 1
        if calls["upsert"] == 2:
            error = RuntimeError("permanent failure")
            error.status_code = 400
            raise error
        for item in kwargs["points"]:
            client.stored[item.id] = item
        return SimpleNamespace(status="completed")

    client.upsert.side_effect = upsert
    client.retrieve.side_effect = lambda **kwargs: [client.stored[item] for item in kwargs["ids"] if item in client.stored]
    service = _qdrant_service(client)
    with pytest.raises(QdrantIndexingError, match="indexed 2 of 3"):
        service.upsert_chunks([_point("p1"), _point("p2"), _point("p3")])
    assert set(client.stored) == {_point("p1")["id"], _point("p2")["id"]}
    assert service.upsert_chunks([_point("p1"), _point("p2"), _point("p3")]) == 3
    assert len(client.stored) == 3


def test_repeated_qdrant_upsert_overwrites_same_ids_without_duplicates(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    client = MagicMock()
    client.stored = {}
    client.upsert.side_effect = lambda **kwargs: (
        client.stored.update({point.id: point for point in kwargs["points"]})
        or SimpleNamespace(status="completed")
    )
    client.retrieve.side_effect = lambda **kwargs: [client.stored[item] for item in kwargs["ids"] if item in client.stored]
    service = _qdrant_service(client)
    points = [_point("p1"), _point("p2")]

    assert service.upsert_chunks(points) == 2
    assert service.upsert_chunks(points) == 2
    assert len(client.stored) == 2


def test_qdrant_reconciliation_deletes_only_stale_points(monkeypatch):
    keep_id = _point("keep")["id"]
    stale_id = _point("stale")["id"]
    client = MagicMock()
    client.scroll.return_value = ([SimpleNamespace(id=keep_id), SimpleNamespace(id=stale_id)], None)
    client.retrieve.return_value = []
    service = _qdrant_service(client)

    assert service.reconcile_contract_points("contract-1", {keep_id}) == 1
    deleted = client.delete.call_args.kwargs["points_selector"].points
    assert deleted == [stale_id]


def test_existing_qdrant_dimension_mismatch_is_not_modified(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    service = _qdrant_service(MagicMock())
    service.client.get_collection.return_value = SimpleNamespace(
        config=SimpleNamespace(params=SimpleNamespace(vectors=SimpleNamespace(size=3)))
    )
    with pytest.raises(RuntimeError, match="existing data was not modified"):
        service._validate_collection_dimension("contracts_test")
    service.client.create_collection.assert_not_called()


def test_production_qdrant_connection_failure_never_uses_memory(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "QDRANT_URL", "https://qdrant.invalid")
    monkeypatch.setattr(settings, "QDRANT_API_KEY", "test-key")
    monkeypatch.delenv("RENDER", raising=False)
    client_calls = []

    def unavailable(*args, **kwargs):
        client_calls.append((args, kwargs))
        raise ConnectionError("unreachable")

    monkeypatch.setattr(qdrant_client, "QdrantClient", unavailable)
    with pytest.raises(RuntimeError, match="refusing volatile fallback"):
        QdrantService()
    assert all(":memory:" not in str(call) for call in client_calls)


@pytest.mark.asyncio
async def test_openai_embedding_response_is_sorted_and_dimension_checked(monkeypatch):
    _configure_openai_embedding(monkeypatch)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "DEFAULT_EMBEDDING_MODEL", "test-model")
    monkeypatch.setattr(embedder.embedding_service, "active_provider", None)
    monkeypatch.setattr(embedder.embedding_service, "active_model", None)
    create = AsyncMock(return_value=SimpleNamespace(data=[
        SimpleNamespace(index=1, embedding=[0.0, 1.0]),
        SimpleNamespace(index=0, embedding=[1.0, 0.0]),
    ]))
    monkeypatch.setattr(embedder.llm_router, "_openai_client", SimpleNamespace(embeddings=SimpleNamespace(create=create)))

    vectors = await embedder._openai_embeddings(["first", "second"], request_id="request-1")
    assert vectors == [[1.0, 0.0], [0.0, 1.0]]
    assert create.await_count == 1


@pytest.mark.asyncio
async def test_embedding_timeout_retries_with_bound_and_then_succeeds(monkeypatch):
    _configure_openai_embedding(monkeypatch)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "EMBEDDING_MAX_RETRIES", 1)
    monkeypatch.setattr(embedder.embedding_service, "active_provider", None)
    monkeypatch.setattr(embedder.embedding_service, "active_model", None)
    create = AsyncMock(side_effect=[
        TimeoutError(),
        SimpleNamespace(data=[SimpleNamespace(index=0, embedding=[0.2, 0.8])]),
    ])
    monkeypatch.setattr(embedder.llm_router, "_openai_client", SimpleNamespace(embeddings=SimpleNamespace(create=create)))
    monkeypatch.setattr(embedder.asyncio, "sleep", AsyncMock())

    vectors = await embedder._openai_embeddings(["text"])
    assert vectors == [[0.2, 0.8]]
    assert create.await_count == 2


@pytest.mark.asyncio
async def test_embedding_rate_limit_retries_then_succeeds(monkeypatch):
    _configure_openai_embedding(monkeypatch)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "EMBEDDING_MAX_RETRIES", 1)
    monkeypatch.setattr(embedder.embedding_service, "active_provider", None)
    monkeypatch.setattr(embedder.embedding_service, "active_model", None)
    limited = RuntimeError("rate limited")
    limited.status_code = 429
    create = AsyncMock(side_effect=[
        limited,
        SimpleNamespace(data=[SimpleNamespace(index=0, embedding=[0.2, 0.8])]),
    ])
    monkeypatch.setattr(embedder.llm_router, "_openai_client", SimpleNamespace(embeddings=SimpleNamespace(create=create)))
    monkeypatch.setattr(embedder.asyncio, "sleep", AsyncMock())

    assert await embedder._openai_embeddings(["text"]) == [[0.2, 0.8]]
    assert create.await_count == 2


@pytest.mark.asyncio
async def test_embedding_auth_failure_is_not_retried_or_fallbacked(monkeypatch):
    _configure_openai_embedding(monkeypatch)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(settings, "EMBEDDING_MAX_RETRIES", 3)
    monkeypatch.setattr(embedder.embedding_service, "active_provider", None)
    monkeypatch.setattr(embedder.embedding_service, "active_model", None)
    error = RuntimeError("secret must not appear in user-facing error")
    error.status_code = 401
    create = AsyncMock(side_effect=error)
    monkeypatch.setattr(embedder.llm_router, "_openai_client", SimpleNamespace(embeddings=SimpleNamespace(create=create)))

    with pytest.raises(EmbeddingProviderError, match="rejected credentials"):
        await embedder._openai_embeddings(["text"])
    assert create.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [[], [SimpleNamespace(index=0, embedding=[1.0])]])
async def test_embedding_empty_and_wrong_dimension_batches_are_rejected(monkeypatch, data):
    _configure_openai_embedding(monkeypatch)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(embedder.embedding_service, "active_provider", None)
    monkeypatch.setattr(embedder.embedding_service, "active_model", None)
    create = AsyncMock(return_value=SimpleNamespace(data=data))
    monkeypatch.setattr(embedder.llm_router, "_openai_client", SimpleNamespace(embeddings=SimpleNamespace(create=create)))

    with pytest.raises(EmbeddingProviderError):
        await embedder._openai_embeddings(["text"])


def _fake_db_for_indexing(contract, existing_rows=None):
    result = MagicMock()
    result.scalars.return_value.all.return_value = existing_rows or []
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    db.get = AsyncMock(return_value=contract)
    db.add_all = MagicMock()
    return db


@pytest.mark.asyncio
async def test_index_contract_marks_ready_only_after_verified_qdrant_and_db(monkeypatch):
    _configure_openai_embedding(monkeypatch)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(contracts_api.qdrant_service, "assert_embedding_fingerprint", lambda *_args: None)
    contract = Contract(
        id="contract-1", filename="sample.pdf", file_path="/tmp/sample.pdf",
        file_hash="a" * 64, file_size_bytes=10, total_pages=1, status="PROCESSING",
    )
    db = _fake_db_for_indexing(contract)
    monkeypatch.setattr(
        contracts_api.embedding_service, "get_batch_embeddings",
        AsyncMock(side_effect=lambda texts, **_: [[0.1, 0.2] for _ in texts]),
    )
    monkeypatch.setattr(contracts_api.qdrant_service, "upsert_chunks", lambda points, _request: len(points))
    monkeypatch.setattr(
        contracts_api.qdrant_service, "reconcile_contract_points",
        lambda _contract, keep_ids, _request, **_kwargs: len(keep_ids),
    )

    result = await contracts_api._index_contract(
        contract, db, "request-1", parsed_doc={
            "total_pages": 1,
            "pages": [{"page_number": 1, "content": "The parties agree to a reasonable limitation of liability."}],
        },
    )
    assert result.status == "READY"
    db.add_all.assert_called_once()
    assert db.commit.await_count == 2


@pytest.mark.asyncio
async def test_db_failure_after_qdrant_keeps_index_recoverable_and_marks_failed(monkeypatch):
    _configure_openai_embedding(monkeypatch)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(contracts_api.qdrant_service, "assert_embedding_fingerprint", lambda *_args: None)
    contract = Contract(
        id="contract-1", filename="sample.pdf", file_path="/tmp/sample.pdf",
        file_hash="a" * 64, file_size_bytes=10, total_pages=1, status="PROCESSING",
    )
    db = _fake_db_for_indexing(contract)
    db.commit = AsyncMock(side_effect=[None, RuntimeError("database write failed"), None])
    embedding = AsyncMock(side_effect=lambda texts, **_: [[0.1, 0.2] for _ in texts])
    monkeypatch.setattr(contracts_api.embedding_service, "get_batch_embeddings", embedding)
    upsert = MagicMock(side_effect=lambda points, _request: len(points))
    monkeypatch.setattr(contracts_api.qdrant_service, "upsert_chunks", upsert)
    monkeypatch.setattr(
        contracts_api.qdrant_service, "reconcile_contract_points",
        lambda _contract, keep_ids, _request, **_kwargs: len(keep_ids),
    )

    with pytest.raises(contracts_api.ContractIndexingError, match="postgres_persistence"):
        await contracts_api._index_contract(
            contract, db, "request-1", parsed_doc={
                "total_pages": 1,
                "pages": [{"page_number": 1, "content": "The parties agree to a reasonable limitation of liability."}],
            },
        )
    assert upsert.called
    assert contract.status == "FAILED"
    assert "database write failed" not in contract.error_message


@pytest.mark.asyncio
async def test_retry_endpoint_is_idempotent_for_ready_contract(monkeypatch):
    contract = Contract(
        id="contract-1", filename="sample.pdf", file_path="/tmp/sample.pdf",
        file_hash="a" * 64, file_size_bytes=10, total_pages=1, status="READY",
        user_id="owner-1", is_guest=False,
    )
    result = MagicMock()
    result.scalars.return_value.first.return_value = contract
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    owner = SimpleNamespace(id="owner-1")
    monkeypatch.setattr(contracts_api, "get_current_user_optional", AsyncMock(return_value=owner))
    index = AsyncMock(side_effect=AssertionError("READY contract must not be reindexed"))
    monkeypatch.setattr(contracts_api, "_index_contract", index)
    from starlette.requests import Request
    request = Request({"type": "http", "method": "POST", "path": "/retry", "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http"})

    response = await contracts_api.retry_contract_indexing("contract-1", request, None, db)
    assert response.status == "READY"
    index.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_endpoint_rejects_cross_user_access(monkeypatch):
    contract = Contract(
        id="contract-1", filename="sample.pdf", file_path="/tmp/sample.pdf",
        file_hash="a" * 64, file_size_bytes=10, total_pages=1, status="FAILED",
        user_id="owner-1", is_guest=False,
    )
    result = MagicMock()
    result.scalars.return_value.first.return_value = contract
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    monkeypatch.setattr(contracts_api, "get_current_user_optional", AsyncMock(return_value=SimpleNamespace(id="other-user")))
    from fastapi import HTTPException
    from starlette.requests import Request
    request = Request({"type": "http", "method": "POST", "path": "/retry", "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http"})

    with pytest.raises(HTTPException) as error:
        await contracts_api.retry_contract_indexing("contract-1", request, None, db)
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_concurrent_retry_claim_allows_only_one_indexer(monkeypatch):
    contract = Contract(
        id="contract-1", filename="sample.pdf", file_path="/tmp/sample.pdf",
        file_hash="a" * 64, file_size_bytes=10, total_pages=1, status="FAILED",
        user_id="owner-1", is_guest=False,
    )
    result = MagicMock()
    result.scalars.return_value.first.return_value = contract
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    owner = SimpleNamespace(id="owner-1")
    monkeypatch.setattr(contracts_api, "get_current_user_optional", AsyncMock(return_value=owner))
    release_first = asyncio.Event()
    entered_first = asyncio.Event()

    async def slow_index(item, *_args, **_kwargs):
        entered_first.set()
        await release_first.wait()
        item.status = "READY"
        return item

    monkeypatch.setattr(contracts_api, "_index_contract", slow_index)
    from fastapi import HTTPException
    from starlette.requests import Request

    def request():
        return Request({"type": "http", "method": "POST", "path": "/retry", "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http"})

    first = asyncio.create_task(contracts_api.retry_contract_indexing("contract-1", request(), None, db))
    await entered_first.wait()
    with pytest.raises(HTTPException) as error:
        await contracts_api.retry_contract_indexing("contract-1", request(), None, db)
    assert error.value.status_code == 409
    release_first.set()
    assert (await first).status == "READY"


@pytest.mark.asyncio
async def test_audit_rejects_failed_contract_before_workflow(monkeypatch):
    contract = Contract(
        id="contract-1", filename="sample.pdf", file_path="/tmp/sample.pdf",
        file_hash="a" * 64, file_size_bytes=10, total_pages=1, status="FAILED",
        user_id="owner-1", is_guest=False,
    )
    result = MagicMock()
    result.scalars.return_value.first.return_value = contract
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    monkeypatch.setattr(audit_api, "get_current_user_optional", AsyncMock(return_value=SimpleNamespace(id="owner-1")))
    workflow = SimpleNamespace(ainvoke=AsyncMock())
    monkeypatch.setattr(audit_api, "audit_graph", workflow)
    from fastapi import HTTPException
    from starlette.requests import Request
    request = Request({"type": "http", "method": "POST", "path": "/audit", "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http"})

    with pytest.raises(HTTPException) as error:
        await audit_api.run_contract_audit("contract-1", request, None, db)
    assert error.value.status_code == 409
    workflow.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_audit_runs_for_ready_contract(monkeypatch):
    contract = Contract(
        id="contract-1", filename="sample.pdf", file_path="/tmp/sample.pdf",
        file_hash="a" * 64, file_size_bytes=10, total_pages=1, status="READY",
        user_id="owner-1", is_guest=False,
    )
    chunk = SimpleNamespace(
        id="chunk-1", page_number=1, section_title="Liability", content="Liability is capped.",
        parent_id=None, is_parent=False,
    )
    contract_result = MagicMock()
    contract_result.scalars.return_value.first.return_value = contract
    chunks_result = MagicMock()
    chunks_result.scalars.return_value.all.return_value = [chunk]
    audit_response = SimpleNamespace(id="audit-1")
    final_result = MagicMock()
    final_result.scalars.return_value.first.return_value = audit_response
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[contract_result, chunks_result, final_result])
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.add = MagicMock()
    db.add_all = MagicMock()
    monkeypatch.setattr(audit_api, "get_current_user_optional", AsyncMock(return_value=SimpleNamespace(id="owner-1")))
    monkeypatch.setattr(audit_api, "get_default_playbook_rules", lambda: ("Test", []))
    workflow = SimpleNamespace(ainvoke=AsyncMock(return_value={
        "overall_risk_score": 0.0, "risk_level": "LOW", "executive_summary": "Reviewed.", "verified_findings": [],
    }))
    monkeypatch.setattr(audit_api, "audit_graph", workflow)
    from starlette.requests import Request
    request = Request({"type": "http", "method": "POST", "path": "/audit", "headers": [], "query_string": b"", "server": ("test", 80), "scheme": "http"})

    result = await audit_api.run_contract_audit("contract-1", request, None, db)
    assert result is audit_response
    workflow.ainvoke.assert_awaited_once()
