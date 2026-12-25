from __future__ import annotations

import asyncio
import heapq
import logging
import re
import unicodedata
from typing import Any

from rank_bm25 import BM25Okapi

from app.core.observability import profile_stage
from app.services.embedding.embedder import EmbeddingProviderUnavailable, embedding_service
from app.services.vector_store.qdrant_client import qdrant_service

logger = logging.getLogger(__name__)

# Keep identifiers such as 12.3, 73-A, Article21 and 21/2 intact. Separators
# are normalized before tokenization so hyphenated legal terms also match.
_TOKEN_RE = re.compile(r"(?u)[\w]+(?:[./-][\w]+)*")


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
            return child_chunks, BM25Okapi(corpus)
        except Exception as exc:
            logger.warning("BM25 index construction failed (%s)", type(exc).__name__)
            return child_chunks, None

    @classmethod
    async def search(
        cls, query: str, contract_id: str, all_contract_chunks: list[dict[str, Any]],
        top_k: int = 15, sparse_index=None, request_id: str = "unknown", audit_id: str = "unknown",
    ) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not tokenize_legal_text(query) or not contract_id or top_k <= 0:
            return []

        dense_hits = []
        try:
            qdrant_service.assert_embedding_fingerprint(qdrant_service.contract_collection)
            with profile_stage("query_embedding", request_id, audit_id=audit_id, item_count=1):
                query_vector = await embedding_service.get_embedding(query, request_id=request_id)
            with profile_stage("dense_qdrant_retrieval", request_id, audit_id=audit_id):
                dense_hits = await asyncio.to_thread(
                    qdrant_service.search_dense, query_vector=query_vector, contract_id=contract_id, limit=30
                )
        except EmbeddingProviderUnavailable:
            logger.info("dense_retrieval_disabled_bm25_only", extra={
                "request_id": request_id, "audit_id": audit_id, "stage": "bm25_search",
            })

        child_chunks, bm25 = sparse_index if sparse_index is not None else cls.build_sparse_index(all_contract_chunks)
        sparse_hits: list[dict[str, Any]] = []
        if bm25 is not None:
            try:
                with profile_stage("bm25_search", request_id, audit_id=audit_id):
                    doc_scores = bm25.get_scores(tokenize_legal_text(query))
                    query_tokens = set(tokenize_legal_text(query))
                    selected = heapq.nlargest(
                        min(30, len(doc_scores)), range(len(doc_scores)), key=lambda index: doc_scores[index]
                    )
                    for index in selected:
                        score = float(doc_scores[index])
                        chunk = child_chunks[index]
                        has_lexical_overlap = bool(query_tokens & set(tokenize_legal_text(chunk.get("content"))))
                        # BM25Okapi can return negative scores for very small
                        # corpora when every document contains a query term.
                        if score > 0 or has_lexical_overlap:
                            sparse_hits.append({
                                "chunk_id": str(chunk.get("id", "")), "score": score,
                                "content": chunk.get("content", ""), "page_number": chunk.get("page_number"),
                                "parent_id": chunk.get("parent_id"), "section_title": chunk.get("section_title"),
                            })
            except Exception as exc:
                logger.warning("BM25 search failed (%s)", type(exc).__name__)

        with profile_stage("hybrid_score_fusion", request_id, audit_id=audit_id):
            return cls.reciprocal_rank_fusion(dense_hits or [], sparse_hits, k=60)[:top_k]


hybrid_search_engine = HybridSearchEngine()
