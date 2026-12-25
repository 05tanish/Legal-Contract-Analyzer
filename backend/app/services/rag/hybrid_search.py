from __future__ import annotations

import asyncio
import heapq
import logging
import re
import unicodedata
from typing import Any

from rank_bm25 import BM25Plus

from app.core.config import settings
from app.core.observability import profile_stage
from app.services.embedding.embedder import EmbeddingProviderUnavailable, embedding_service
from app.services.vector_store.qdrant_client import qdrant_service

logger = logging.getLogger(__name__)

# Keep identifiers such as 12.3, 73-A, Article21 and 21/2 intact. Separators
# are normalized before tokenization so hyphenated legal terms also match.
_TOKEN_RE = re.compile(r"(?u)[\w]+(?:[./-][\w]+)*")


def _batch_query_unsupported(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    return status in {404, 405} or isinstance(exc, (AttributeError, NotImplementedError))


def normalize_search_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).casefold()
    text = text.replace("\u00ad", "")
    text = re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "", text)
    return text


def tokenize_legal_text(value: Any) -> list[str]:
    normalized = normalize_search_text(value)
    tokens: list[str] = []
    for token in _TOKEN_RE.findall(normalized):
        # Retain the whole legal identifier and its pieces: "section 73",
        # "12.3", "73-a" and queries with punctuation all remain searchable.
        tokens.append(token)
        if any(mark in token for mark in (".", "/", "-")):
            tokens.extend(part for part in re.split(r"[./-]+", token) if part)
    return tokens


class HybridSearchEngine:
    """Per-audit BM25 plus Qdrant dense retrieval combined by RRF."""

    @staticmethod
    def reciprocal_rank_fusion(
        dense_results: list[dict[str, Any]], sparse_results: list[dict[str, Any]], k: int = 60
    ) -> list[dict[str, Any]]:
        scores: dict[str, float] = {}
        item_lookup: dict[str, dict[str, Any]] = {}
        for source in (dense_results, sparse_results):
            seen: set[str] = set()
            for rank, original in enumerate(source):
                if not isinstance(original, dict):
                    continue
                cid = original.get("chunk_id") or original.get("id")
                if cid is None:
                    # Inputs without stable IDs are intentionally source-local.
                    cid = f"anonymous:{id(original)}"
                cid = str(cid)
                if cid in seen:
                    continue
                seen.add(cid)
                scores[cid] = scores.get(cid, 0.0) + 1.0 / (max(0, k) + rank + 1)
                if cid not in item_lookup:
                    item_lookup[cid] = {**original, "chunk_id": cid}

        ranked_ids = heapq.nlargest(len(scores), scores, key=lambda cid: (scores[cid], cid))
        return [{**item_lookup[cid], "rrf_score": scores[cid]} for cid in ranked_ids]

    @staticmethod
    def build_sparse_index(all_contract_chunks: list[dict[str, Any]]):
        child_chunks = [
            chunk for chunk in (all_contract_chunks or [])
            if isinstance(chunk, dict) and not chunk.get("is_parent", False)
            and tokenize_legal_text(chunk.get("content"))
        ]
        if not child_chunks:
            return child_chunks, None
        corpus = [tokenize_legal_text(chunk.get("content")) for chunk in child_chunks]
        try:
            # BM25Okapi can assign negative IDF to a term appearing in half a
            # small corpus, making relevant legal-number matches rank below
            # documents with no overlap. BM25Plus keeps the ranking positive.
            return child_chunks, BM25Plus(corpus)
        except Exception as exc:
            logger.warning("BM25 index construction failed (%s)", type(exc).__name__)
            return child_chunks, None

    @classmethod
    async def search(
        cls, query: str, contract_id: str, all_contract_chunks: list[dict[str, Any]],
        top_k: int = 15, sparse_index=None, request_id: str = "unknown", audit_id: str = "unknown",
    ) -> list[dict[str, Any]]:
        results = await cls.search_many(
            [query], contract_id, all_contract_chunks, top_k=top_k, sparse_index=sparse_index,
            request_id=request_id, audit_id=audit_id,
        )
        result = results[0]
        if isinstance(result, Exception):
            raise result
        return result

    @classmethod
    async def search_many(
        cls, queries: list[str], contract_id: str, all_contract_chunks: list[dict[str, Any]],
        top_k: int = 15, sparse_index=None, request_id: str = "unknown", audit_id: str = "unknown",
    ) -> list[list[dict[str, Any]] | Exception]:
        """Retrieve several rule queries with one embedding batch and Qdrant batch.

        Output order always matches input order. Invalid queries return empty
        results. A failed individual Qdrant fallback is returned at that query's
        position so callers can preserve independent rule outcomes.
        """
        if not queries:
            return []
        results: list[list[dict[str, Any]] | Exception] = [[] for _ in queries]
        if not contract_id or top_k <= 0:
            return results

        valid_positions = [
            index for index, query in enumerate(queries)
            if isinstance(query, str) and tokenize_legal_text(query)
        ]
        if not valid_positions:
            return results

        # Deduplicate identical queries for embeddings and vector search, then
        # map the shared result back to every original rule position.
        unique_queries: list[str] = []
        query_to_unique: dict[str, int] = {}
        position_to_unique: dict[int, int] = {}
        for index in valid_positions:
            query = queries[index]
            if query not in query_to_unique:
                query_to_unique[query] = len(unique_queries)
                unique_queries.append(query)
            position_to_unique[index] = query_to_unique[query]

        dense_by_unique: list[list[dict[str, Any]] | Exception] = [[] for _ in unique_queries]
        try:
            if embedding_service.dense_enabled:
                qdrant_service.assert_embedding_fingerprint(qdrant_service.contract_collection)
                with profile_stage("query_embedding", request_id, audit_id=audit_id,
                                   item_count=len(unique_queries),
                                   request_count=(len(unique_queries) + max(1, settings.EMBEDDING_BATCH_SIZE) - 1)
                                   // max(1, settings.EMBEDDING_BATCH_SIZE)):
                    embedding_batch_size = max(1, settings.EMBEDDING_BATCH_SIZE)
                    vectors = []
                    for offset in range(0, len(unique_queries), embedding_batch_size):
                        vectors.extend(await embedding_service.get_batch_embeddings(
                            unique_queries[offset:offset + embedding_batch_size], request_id=request_id
                        ))
                with profile_stage("dense_qdrant_retrieval", request_id, audit_id=audit_id,
                                   item_count=len(unique_queries), request_count=1):
                    try:
                        dense_by_unique = await asyncio.to_thread(
                            qdrant_service.search_dense_batch, vectors, contract_id, 30
                        )
                    except Exception as batch_exc:
                        if not _batch_query_unsupported(batch_exc):
                            dense_by_unique = [batch_exc for _ in vectors]
                        else:
                            # Batch query support can vary across Qdrant deployments.
                            # Only unsupported endpoints fall back; outages and
                            # invalid requests must not trigger a burst of retries.
                            logger.warning("qdrant_batch_search_unsupported_using_single_queries", extra={
                                "request_id": request_id, "audit_id": audit_id,
                                "exception_class": type(batch_exc).__name__, "item_count": len(vectors),
                            })
                            semaphore = asyncio.Semaphore(max(1, int(getattr(settings, "RETRIEVAL_MAX_CONCURRENCY", 4))))

                            async def single(vector):
                                async with semaphore:
                                    return await asyncio.to_thread(
                                        qdrant_service.search_dense, vector, contract_id, 30
                                    )

                            individual = await asyncio.gather(*(single(vector) for vector in vectors),
                                                              return_exceptions=True)
                            dense_by_unique = []
                            for item in individual:
                                if isinstance(item, asyncio.CancelledError):
                                    raise item
                                dense_by_unique.append(item if isinstance(item, Exception) else item)
        except EmbeddingProviderUnavailable:
            logger.info("dense_retrieval_disabled_bm25_only", extra={
                "request_id": request_id, "audit_id": audit_id, "stage": "bm25_search",
            })
        except Exception as exc:
            # A failed embedding batch applies to each rule, while preserving
            # sparse retrieval would hide the provider failure as full coverage.
            for position in valid_positions:
                results[position] = exc
            return results

        child_chunks, bm25 = sparse_index if sparse_index is not None else cls.build_sparse_index(all_contract_chunks)
        for position in valid_positions:
            unique_index = position_to_unique[position]
            dense_hits = dense_by_unique[unique_index]
            if isinstance(dense_hits, Exception):
                results[position] = dense_hits
                continue
            query = queries[position]
            sparse_hits: list[dict[str, Any]] = []
            if bm25 is not None:
                try:
                    with profile_stage("bm25_search", request_id, audit_id=audit_id):
                        query_tokens_list = tokenize_legal_text(query)
                        doc_scores = bm25.get_scores(query_tokens_list)
                        query_tokens = set(query_tokens_list)
                        selected = heapq.nlargest(
                            min(30, len(doc_scores)), range(len(doc_scores)), key=lambda index: doc_scores[index]
                        )
                        for index in selected:
                            score = float(doc_scores[index])
                            chunk = child_chunks[index]
                            content_tokens = set(tokenize_legal_text(chunk.get("content")))
                            if query_tokens & content_tokens:
                                sparse_hits.append({
                                    "chunk_id": str(chunk.get("id", "")), "score": score,
                                    "content": chunk.get("content", ""), "page_number": chunk.get("page_number"),
                                    "parent_id": chunk.get("parent_id"), "section_title": chunk.get("section_title"),
                                })
                except Exception as exc:
                    logger.warning("BM25 search failed (%s)", type(exc).__name__)
            with profile_stage("hybrid_score_fusion", request_id, audit_id=audit_id):
                results[position] = cls.reciprocal_rank_fusion(dense_hits, sparse_hits, k=60)[:top_k]
        return results


hybrid_search_engine = HybridSearchEngine()
