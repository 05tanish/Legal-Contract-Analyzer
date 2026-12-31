import logging
from typing import Any

from langgraph.graph import END, START, StateGraph

from app.services.agents.nodes.extractor import build_skipped_extraction_output, extractor_node
from app.services.agents.nodes.redline import redline_node
from app.services.agents.nodes.retriever import retriever_node
from app.services.agents.nodes.triage import triage_node
from app.services.agents.nodes.verifier import verifier_node
from app.services.agents.state import ContractAuditState

logger = logging.getLogger(__name__)


def _append_route(state: ContractAuditState, step: str) -> list[str]:
    return [*list(state.get("routing_trace") or []), step]


def _skip_reason_before_retrieval(state: ContractAuditState) -> str | None:
    if state.get("error"):
        return "triage_error"
    if not state.get("playbook_rules"):
        return "no_playbook_rules"
    if not state.get("all_chunks"):
        return "empty_contract_chunks"
    return None


def _route_after_triage(state: ContractAuditState) -> str:
    if _skip_reason_before_retrieval(state) is not None:
        return "skip_to_summary"
    return "retriever"


def _route_after_retriever(state: ContractAuditState) -> str:
    outcomes = state.get("retrieval_rule_outcomes")
    if outcomes:
        has_evidence = any(
            outcome.get("status") == "SUCCESS" and bool(outcome.get("chunks"))
            for outcome in outcomes
        )
    else:
        legacy = state.get("retrieved_contexts") or {}
        has_evidence = any(bool(chunks) for chunks in legacy.values())
    return "extractor" if has_evidence else "skip_to_summary"


def _route_after_extractor(state: ContractAuditState) -> str:
    return "verifier" if state.get("extracted_findings") else "redline"


async def _triage_step(state: ContractAuditState) -> dict[str, Any]:
    update = await triage_node(state)
    return {**update, "routing_trace": _append_route(state, "triage")}


async def _retriever_step(state: ContractAuditState) -> dict[str, Any]:
    update = await retriever_node(state)
    return {**update, "routing_trace": _append_route(state, "retriever")}


async def _extractor_step(state: ContractAuditState) -> dict[str, Any]:
    update = await extractor_node(state)
    return {**update, "routing_trace": _append_route(state, "extractor")}


async def _verifier_step(state: ContractAuditState) -> dict[str, Any]:
    update = await verifier_node(state)
    return {**update, "routing_trace": _append_route(state, "verifier")}


async def _skip_to_summary_step(state: ContractAuditState) -> dict[str, Any]:
    has_retrieval_outcomes = bool(state.get("retrieval_rule_outcomes"))
    reason = None if has_retrieval_outcomes else _skip_reason_before_retrieval(state)
    label = reason or "no_retrieved_evidence"
    logger.info(
        "audit_workflow_short_circuited",
        extra={
            "request_id": state.get("request_id", "unknown"),
            "audit_id": state.get("audit_id", "unknown"),
            "stage": "skip_to_summary",
            "outcome": label,
            "item_count": len(state.get("playbook_rules") or []),
        },
    )
    update = build_skipped_extraction_output(state, reason=reason)
    return {**update, "routing_trace": _append_route(state, f"skip_to_summary:{label}")}


async def _redline_step(state: ContractAuditState) -> dict[str, Any]:
    trace = _append_route(state, "redline")
    update = await redline_node({**state, "routing_trace": trace})
    return {**update, "routing_trace": trace}


def build_audit_graph():
    """Construct the LangGraph audit pipeline with conditional routing."""
    workflow = StateGraph(ContractAuditState)

    workflow.add_node("triage", _triage_step)
    workflow.add_node("retriever", _retriever_step)
    workflow.add_node("extractor", _extractor_step)
    workflow.add_node("verifier", _verifier_step)
    workflow.add_node("skip_to_summary", _skip_to_summary_step)
    workflow.add_node("redline", _redline_step)

    workflow.add_edge(START, "triage")
    workflow.add_conditional_edges(
        "triage",
        _route_after_triage,
        {"retriever": "retriever", "skip_to_summary": "skip_to_summary"},
    )
    workflow.add_conditional_edges(
        "retriever",
        _route_after_retriever,
        {"extractor": "extractor", "skip_to_summary": "skip_to_summary"},
    )
    workflow.add_conditional_edges(
        "extractor",
        _route_after_extractor,
        {"verifier": "verifier", "redline": "redline"},
    )
    workflow.add_edge("skip_to_summary", "redline")
    workflow.add_edge("verifier", "redline")
    workflow.add_edge("redline", END)

    app = workflow.compile()
    logger.info("LangGraph Contract Audit Workflow compiled successfully.")
    return app


audit_graph = build_audit_graph()
