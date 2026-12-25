import asyncio
import logging

from app.core.config import settings
from app.core.observability import profile_stage
from app.services.agents.state import ContractAuditState
from app.services.rag.hybrid_search import hybrid_search_engine
from app.services.rag.reranker import legal_reranker

logger = logging.getLogger(__name__)


async def retriever_node(state: ContractAuditState):
    """Run bounded hybrid searches with lexical reranking and shared per-audit BM25."""
    contract_id = state["contract_id"]
    rules = state.get("playbook_rules", [])
    all_chunks = state.get("all_chunks", [])
    parent_map = state.get("parent_chunks_map", {})
    request_id = state.get("request_id", "unknown")
    audit_id = state.get("audit_id", "unknown")

    with profile_stage("bm25_index_build", request_id, audit_id=audit_id, item_count=len(all_chunks)):
        sparse_index = hybrid_search_engine.build_sparse_index(all_chunks)

    semaphore = asyncio.Semaphore(max(1, settings.RETRIEVAL_MAX_CONCURRENCY))

    async def retrieve_one(rule):
        category = rule.get("category", "")
        with profile_stage("query_construction", request_id, audit_id=audit_id):
            unacceptable = " ".join(rule.get("unacceptable_triggers", []))
            query = f"{category} {rule.get('standard_requirement', '')} {unacceptable}"
        async with semaphore:
            candidates = await hybrid_search_engine.search(
                query=query,
                contract_id=contract_id,
                all_contract_chunks=all_chunks,
                top_k=15,
                sparse_index=sparse_index,
                request_id=request_id,
                audit_id=audit_id,
            )
        with profile_stage("lexical_reranking", request_id, audit_id=audit_id, item_count=len(candidates)):
            reranked = legal_reranker.rerank(query=query, candidates=candidates, top_n=4)
        with profile_stage("parent_context_enrichment", request_id, audit_id=audit_id, item_count=len(reranked)):
            for item in reranked:
                parent_id = item.get("parent_id")
                item["parent_full_text"] = parent_map.get(parent_id, item["content"])
        return category, reranked

    # gather preserves playbook rule order; semaphore caps provider and Qdrant load.
    results = await asyncio.gather(*(retrieve_one(rule) for rule in rules))
    retrieved_contexts = {category: contexts for category, contexts in results}
    logger.info("retrieval_completed", extra={"request_id": request_id, "audit_id": audit_id, "item_count": len(results)})
    return {"retrieved_contexts": retrieved_contexts}
