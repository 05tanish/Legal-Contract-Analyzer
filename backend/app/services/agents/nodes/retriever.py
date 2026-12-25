import asyncio
import logging
from typing import Any

from app.core.config import settings
from app.core.observability import profile_stage
from app.services.agents.state import ContractAuditState
from app.services.rag.hybrid_search import hybrid_search_engine
from app.services.rag.reranker import legal_reranker

logger = logging.getLogger(__name__)
_MAX_PARENT_CONTEXT_CHARS = 12000


async def retriever_node(state: ContractAuditState):
    """Retrieve each playbook rule independently and preserve its outcome/order."""
    contract_id = state["contract_id"]
    rules = state.get("playbook_rules", [])
    all_chunks = state.get("all_chunks", [])
    parent_map = state.get("parent_chunks_map", {})
    request_id = state.get("request_id", "unknown")
    audit_id = state.get("audit_id", "unknown")

    with profile_stage("bm25_index_build", request_id, audit_id=audit_id, item_count=len(all_chunks)):
        sparse_index = hybrid_search_engine.build_sparse_index(all_chunks)
    semaphore = asyncio.Semaphore(max(1, settings.RETRIEVAL_MAX_CONCURRENCY))

    queries = []
    for index, rule in enumerate(rules):
        with profile_stage("query_construction", request_id, audit_id=audit_id):
            triggers = rule.get("unacceptable_triggers") or []
            queries.append(" ".join(filter(None, [
                str(rule.get("category") or f"Rule {index + 1}"),
                str(rule.get("standard_requirement") or ""),
                " ".join(map(str, triggers)),
            ])))

    batch_results = None
    if callable(getattr(hybrid_search_engine, "search_many", None)) and queries:
        try:
            batch_results = await hybrid_search_engine.search_many(
                queries=queries, contract_id=contract_id, all_contract_chunks=all_chunks,
                top_k=15, sparse_index=sparse_index, request_id=request_id, audit_id=audit_id,
            )
            if len(batch_results) != len(queries):
                raise RuntimeError("Batch retrieval returned a result count that does not match the rules")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Shared batch failures are explicitly attached to each affected
            # rule; they cannot masquerade as a no-evidence result.
            batch_results = [exc for _ in queries]

    async def retrieve_one(index: int, rule: dict[str, Any]) -> dict[str, Any]:
        category = str(rule.get("category") or f"Rule {index + 1}")
        rule_id = f"rule_{index}:{category}"
        try:
            query = queries[index]
            if batch_results is not None:
                candidates = batch_results[index]
                if isinstance(candidates, BaseException):
                    raise candidates
            else:
                async with semaphore:
                    candidates = await hybrid_search_engine.search(
                        query=query, contract_id=contract_id, all_contract_chunks=all_chunks,
                        top_k=15, sparse_index=sparse_index, request_id=request_id, audit_id=audit_id,
                    )
            with profile_stage("lexical_reranking", request_id, audit_id=audit_id, item_count=len(candidates)):
                reranked = legal_reranker.rerank(query=query, candidates=candidates, top_n=4)
            if not reranked:
                return {"rule_id": rule_id, "rule_index": index, "category": category,
                        "status": "NO_RESULTS", "chunks": [], "error": None}
            with profile_stage("parent_context_enrichment", request_id, audit_id=audit_id, item_count=len(reranked)):
                for item in reranked:
                    parent = parent_map.get(item.get("parent_id")) or item.get("content", "")
                    item["parent_full_text"] = parent[:_MAX_PARENT_CONTEXT_CHARS]
            return {"rule_id": rule_id, "rule_index": index, "category": category,
                    "status": "SUCCESS", "chunks": reranked, "error": None}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "rule_retrieval_failed",
                extra={"request_id": request_id, "audit_id": audit_id, "rule_id": rule_id,
                       "stage": "rule_retrieval", "exception_class": type(exc).__name__},
            )
            return {"rule_id": rule_id, "rule_index": index, "category": category,
                    "status": "FAILED", "chunks": [], "error": type(exc).__name__}

    # gather(return_exceptions=True) ensures one unexpected task-level failure
    # cannot erase independent rule outcomes. retrieve_one already translates
    # operational failures to FAILED while cancellation remains cancellation.
    raw = await asyncio.gather(
        *(retrieve_one(index, rule) for index, rule in enumerate(rules)), return_exceptions=True
    )
    outcomes = []
    for index, item in enumerate(raw):
        if isinstance(item, BaseException):
            rule = rules[index]
            outcomes.append({"rule_id": f"rule_{index}:{rule.get('category', '')}", "rule_index": index,
                             "category": rule.get("category", f"Rule {index + 1}"), "status": "FAILED",
                             "chunks": [], "error": type(item).__name__})
        else:
            outcomes.append(item)
    logger.info(
        "retrieval_completed",
        extra={"request_id": request_id, "audit_id": audit_id, "item_count": len(outcomes),
               "retrieved_rule_count": sum(o["status"] == "SUCCESS" for o in outcomes),
               "failed_rule_count": sum(o["status"] == "FAILED" for o in outcomes)},
    )
    # Keep the legacy category map for clients/debuggers. Duplicate categories
    # are also represented without loss in the ordered rule outcomes.
    legacy_contexts = {}
    for outcome in outcomes:
        legacy_contexts[outcome["rule_id"]] = outcome["chunks"]
        legacy_contexts.setdefault(outcome["category"], outcome["chunks"])
    return {"retrieved_contexts": legacy_contexts, "retrieval_rule_outcomes": outcomes}
