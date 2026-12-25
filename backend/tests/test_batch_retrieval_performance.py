from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import settings
from app.services.agents.nodes import retriever as retriever_module
from app.services.rag.hybrid_search import HybridSearchEngine
from app.services.vector_store.qdrant_client import QdrantService


@pytest.mark.asyncio
async def test_search_many_batches_embeddings_and_qdrant_queries_in_rule_order(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    queries = ["Section 73 damages", "Section 74 penalty", "Section 73 damages"]
    chunks = [
        {"id": "c73", "content": "Section 73 damages may be claimed.", "page_number": 3},
        {"id": "c74", "content": "Section 74 penalty is limited.", "page_number": 4},
    ]
    vectors = AsyncMock(side_effect=lambda texts, **_: [[float(i + 1)] for i, _ in enumerate(texts)])
    dense = [
        [{"chunk_id": "c73", "content": chunks[0]["content"], "page_number": 3, "score": 0.9}],
        [{"chunk_id": "c74", "content": chunks[1]["content"], "page_number": 4, "score": 0.8}],
    ]
    batch_search = AsyncMock()

    def search_dense_batch(query_vectors, contract_id, limit):
        assert contract_id == "contract-a"
        assert limit == 30
        return dense[: len(query_vectors)]

    monkeypatch.setattr("app.services.rag.hybrid_search.embedding_service.get_batch_embeddings", vectors)
    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.assert_embedding_fingerprint", lambda *_: None)
    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense_batch", search_dense_batch)
    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense", batch_search)

    result = await HybridSearchEngine.search_many(queries, "contract-a", chunks, top_k=5)

    assert len(result) == 3
    assert all(not isinstance(item, Exception) for item in result)
    assert [item[0]["chunk_id"] for item in result] == ["c73", "c74", "c73"]
    assert vectors.await_count == 1
    assert vectors.await_args.args[0] == queries[:2]
    batch_search.assert_not_called()


@pytest.mark.asyncio
async def test_search_many_marks_only_failed_qdrant_fallback_rules_failed(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("app.services.rag.hybrid_search.embedding_service.get_batch_embeddings",
                        AsyncMock(return_value=[[0.1], [0.2]]))
    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.assert_embedding_fingerprint", lambda *_: None)

    class BatchEndpointMissing(Exception):
        status_code = 404

    def fail_batch(*_args, **_kwargs):
        raise BatchEndpointMissing("batch endpoint unavailable")

    calls = []

    def individual(vector, _contract_id, _limit):
        calls.append(vector)
        if vector == [0.2]:
            raise TimeoutError("provider detail must not be exposed")
        return [{"chunk_id": "ok", "content": "Section 73 damages", "score": 1.0}]

    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense_batch", fail_batch)
    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense", individual)

    results = await HybridSearchEngine.search_many(["Section 73", "Section 74"], "contract-a", [])

    assert results[0] and results[0][0]["chunk_id"] == "ok"
    assert isinstance(results[1], TimeoutError)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_search_many_does_not_fan_out_after_qdrant_outage(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("app.services.rag.hybrid_search.embedding_service.get_batch_embeddings",
                        AsyncMock(return_value=[[0.1], [0.2]]))
    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.assert_embedding_fingerprint", lambda *_: None)
    outage = TimeoutError("Qdrant is unavailable")
    single_search = AsyncMock()

    def fail_batch(*_args, **_kwargs):
        raise outage

    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense_batch", fail_batch)
    monkeypatch.setattr("app.services.rag.hybrid_search.qdrant_service.search_dense", single_search)

    results = await HybridSearchEngine.search_many(["Section 73", "Section 74"], "contract-a", [])

    assert len(results) == 2
    assert all(isinstance(result, TimeoutError) and str(result) == str(outage) for result in results)
    single_search.assert_not_called()


def test_qdrant_batch_preserves_order_and_contract_child_filter(monkeypatch):
    captured = {}
    service = QdrantService.__new__(QdrantService)
    service.contract_collection = "contracts"
    service._validate_embedding_fingerprint = lambda _collection: None

    def query_batch_points(**kwargs):
        captured.update(kwargs)
        return [
            SimpleNamespace(points=[SimpleNamespace(payload={"chunk_id": "first", "content": "A"}, score=0.9)]),
            SimpleNamespace(points=[SimpleNamespace(payload={"chunk_id": "second", "content": "B"}, score=0.8)]),
        ]

    service.client = SimpleNamespace(query_batch_points=query_batch_points)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)

    results = service.search_dense_batch([[0.1, 0.2], [0.3, 0.4]], "contract-a", 7)

    assert [[item["chunk_id"] for item in group] for group in results] == [["first"], ["second"]]
    assert captured["collection_name"] == "contracts"
    assert captured["timeout"] == settings.QDRANT_OPERATION_TIMEOUT_SECONDS
    requests = captured["requests"]
    assert [request.query for request in requests] == [[0.1, 0.2], [0.3, 0.4]]
    assert all(request.limit == 7 and request.with_payload is True for request in requests)
    assert all(
        any(condition.key == "contract_id" and condition.match.value == "contract-a"
            for condition in request.filter.must)
        and any(condition.key == "is_parent" and condition.match.value is False
                for condition in request.filter.must)
        for request in requests
    )


def test_local_qdrant_batch_matches_individual_searches(monkeypatch):
    from qdrant_client import QdrantClient, models

    service = QdrantService.__new__(QdrantService)
    service.contract_collection = "batch-parity"
    service.client = QdrantClient(":memory:")
    service.client.create_collection(
        collection_name=service.contract_collection,
        vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE),
    )
    service.client.upsert(
        collection_name=service.contract_collection,
        points=[
            models.PointStruct(id=1, vector=[1.0, 0.0], payload={
                "contract_id": "contract-a", "is_parent": False, "chunk_id": "one", "content": "A",
            }),
            models.PointStruct(id=2, vector=[0.0, 1.0], payload={
                "contract_id": "contract-a", "is_parent": False, "chunk_id": "two", "content": "B",
            }),
            models.PointStruct(id=3, vector=[0.9, 0.1], payload={
                "contract_id": "other-contract", "is_parent": False, "chunk_id": "private", "content": "C",
            }),
            models.PointStruct(id=4, vector=[0.9, 0.1], payload={
                "contract_id": "contract-a", "is_parent": True, "chunk_id": "parent", "content": "D",
            }),
        ],
        wait=True,
    )
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSIONS", 2)
    monkeypatch.setattr(service, "_validate_embedding_fingerprint", lambda _collection: None)

    vectors = [[1.0, 0.0], [0.0, 1.0]]
    singles = [service.search_dense(vector, "contract-a", 5) for vector in vectors]
    batched = service.search_dense_batch(vectors, "contract-a", 5)

    assert batched == singles
    assert [[hit["chunk_id"] for hit in group] for group in batched] == [["one", "two"], ["two", "one"]]


@pytest.mark.asyncio
async def test_retriever_submits_one_ordered_query_batch_and_preserves_duplicate_rules(monkeypatch):
    monkeypatch.setattr(settings, "RETRIEVAL_MAX_CONCURRENCY", 2)
    recorded = {}

    class BatchEngine:
        @staticmethod
        def build_sparse_index(chunks):
            return chunks, None

        @staticmethod
        async def search_many(**kwargs):
            recorded.update(kwargs)
            return [
                [{"chunk_id": "one", "content": "Evidence one", "page_number": 1}],
                [],
                [{"chunk_id": "three", "content": "Evidence three", "page_number": 3}],
            ]

    monkeypatch.setattr(retriever_module, "hybrid_search_engine", BatchEngine)
    result = await retriever_module.retriever_node({
        "contract_id": "contract-a", "all_chunks": [], "parent_chunks_map": {},
        "playbook_rules": [
            {"category": "Same", "standard_requirement": "First rule"},
            {"category": "Same", "standard_requirement": "Second rule"},
            {"category": "Third", "standard_requirement": "Third rule"},
        ],
    })

    outcomes = result["retrieval_rule_outcomes"]
    assert recorded["queries"] == ["Same First rule", "Same Second rule", "Third Third rule"]
    assert [outcome["rule_index"] for outcome in outcomes] == [0, 1, 2]
    assert [outcome["status"] for outcome in outcomes] == ["SUCCESS", "NO_RESULTS", "SUCCESS"]
    assert [outcome["chunks"][0]["chunk_id"] for outcome in (outcomes[0], outcomes[2])] == ["one", "three"]
