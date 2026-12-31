from typing import TypedDict, List, Dict, Any, Optional, NotRequired
from app.schemas.audit import ExtractedFinding

class ContractAuditState(TypedDict):
    contract_id: str
    contract_text: str
    contract_type: str
    total_pages: NotRequired[int]
    playbook_name: str
    playbook_rules: List[Dict[str, Any]]
    all_chunks: List[Dict[str, Any]]
    parent_chunks_map: Dict[str, str] # parent_id -> full parent text
    retrieved_contexts: Dict[str, List[Dict[str, Any]]] # rule_category -> list of reranked chunks
    retrieval_rule_outcomes: NotRequired[List[Dict[str, Any]]]
    retrieval_fallback_meta: NotRequired[Dict[str, Any]]
    extraction_rule_outcomes: NotRequired[List[Dict[str, Any]]]
    audit_coverage: NotRequired[Dict[str, Any]]
    routing_trace: NotRequired[List[str]]
    legal_contexts: Optional[Dict[str, List[Dict[str, Any]]]] # rule_category -> matching Indian Acts/Cases
    extracted_findings: List[ExtractedFinding]
    verified_findings: List[Dict[str, Any]]
    overall_risk_score: float
    potential_risk_score: NotRequired[float]
    potential_risk_count: NotRequired[int]
    review_complete: NotRequired[bool]
    risk_level: str
    executive_summary: str
    query_mode: Optional[str] # CONTRACT_ONLY, LEGAL_ONLY, HYBRID
    error: Optional[str]
    request_id: NotRequired[str]
    audit_id: NotRequired[str]
    failed_extraction_rules: NotRequired[List[str]]
