from typing import List, Dict, Any
from rank_bm25 import BM25Okapi
from app.services.vector_store.qdrant_client import qdrant_service
from app.services.embedding.embedder import embedding_service
from app.core.observability import profile_stage
import asyncio
import logging

logger = logging.getLogger(__name__)

class HybridSearchEngine:
    """
    Implements Dual-Stage Hybrid Search:
    - Dense Semantic Search (Qdrant Cosine Similarity)
    - Sparse Lexical Search (BM25 Okapi for exact clause names & legal numbers)
    - Reciprocal Rank Fusion (RRF) combines both rankings
    """

    @staticmethod
    def reciprocal_rank_fusion(dense_results: List[Dict[str, Any]], sparse_results: List[Dict[str, Any]], k: int = 60) -> List[Dict[str, Any]]:
        scores = {}
        item_lookup = {}

        # Process dense scores
        for rank, item in enumerate(dense_results):
            cid = item.get("chunk_id") or item.get("id") or f"dense_{rank}"
            item["chunk_id"] = cid
            scores[cid] = scores.get(cid, 0.0) + (1.0 / (k + rank + 1))
            item_lookup[cid] = item

        # Process sparse scores
        for rank, item in enumerate(sparse_results):
            cid = item.get("chunk_id") or item.get("id") or f"sparse_{rank}"
            item["chunk_id"] = cid
            scores[cid] = scores.get(cid, 0.0) + (1.0 / (k + rank + 1))
            if cid not in item_lookup:
                item_lookup[cid] = item

        # Sort combined candidates by fused RRF score descending
        sorted_cids = sorted(scores.keys(), key=lambda x: scores[x], reverse=True)
        fused_items = []
        for cid in sorted_cids:
            item = item_lookup[cid].copy()
            item["rrf_score"] = scores[cid]
            fused_items.append(item)

        return fused_items

    @staticmethod
    def build_sparse_index(all_contract_chunks: List[Dict[str, Any]]):
        child_chunks = [c for c in all_contract_chunks if not c.get("is_parent", False) and c.get("content", "").strip()]
        if not child_chunks:
            return child_chunks, None
        corpus = [c["content"].lower().split() for c in child_chunks]
        try:
            return child_chunks, BM25Okapi(corpus) if corpus and any(corpus) else None
        except Exception as exc:
            logger.warning("BM25 index construction failed (%s)", type(exc).__name__)
            return child_chunks, None

    @classmethod
    async def search(
        cls, query: str, contract_id: str, all_contract_chunks: List[Dict[str, Any]],
        top_k: int = 15, sparse_index=None, request_id: str = "unknown", audit_id: str = "unknown",
    ) -> List[Dict[str, Any]]:
        with profile_stage("query_embedding", request_id, audit_id=audit_id, item_count=1):
            query_vector = await embedding_service.get_embedding(query)

        # The Qdrant client is synchronous. Move the network wait off the event loop.
        with profile_stage("dense_qdrant_retrieval", request_id, audit_id=audit_id):
            dense_hits = await asyncio.to_thread(
                qdrant_service.search_dense, query_vector=query_vector, contract_id=contract_id, limit=30
            )

        sparse_hits = []
        child_chunks, bm25 = sparse_index or cls.build_sparse_index(all_contract_chunks)
        if bm25 is not None:
            try:
                with profile_stage("bm25_search", request_id, audit_id=audit_id):
                    doc_scores = bm25.get_scores(query.lower().split())
                    top_sparse_indices = sorted(
                        range(len(doc_scores)), key=lambda i: doc_scores[i], reverse=True
                    )[:30]
                    for idx in top_sparse_indices:
                        if doc_scores[idx] > 0:
                            chunk = child_chunks[idx]
                            sparse_hits.append({
                                "chunk_id": chunk["id"], "score": float(doc_scores[idx]),
                                "content": chunk["content"], "page_number": chunk["page_number"],
                                "parent_id": chunk.get("parent_id"), "section_title": chunk.get("section_title"),
                            })
            except Exception as exc:
                logger.warning("BM25 search failed (%s)", type(exc).__name__)

        # 3. Reciprocal Rank Fusion
        with profile_stage("hybrid_score_fusion", request_id, audit_id=audit_id):
            fused_candidates = cls.reciprocal_rank_fusion(dense_hits, sparse_hits, k=60)
            return fused_candidates[:top_k]

hybrid_search_engine = HybridSearchEngine()

