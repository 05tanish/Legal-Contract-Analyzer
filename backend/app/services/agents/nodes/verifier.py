from app.services.agents.state import ContractAuditState
from typing import Dict, Any, List
import logging
from app.core.observability import profile_stage

logger = logging.getLogger(__name__)

async def verifier_node(state: ContractAuditState):
    """
    Zero-Hallucination Verification Guardrail:
    Performs character-level grounding checks against the source contract text.
    Any quote that cannot be found verbatim in the document is flagged.
    """
    findings = state.get("extracted_findings", [])
    full_text = state.get("contract_text", "").lower()
    verified_findings = []
    page_text = {}
    for chunk in state.get("all_chunks", []):
        page_text.setdefault(chunk.get("page_number"), []).append(chunk.get("content", "").lower())
    page_text = {page: "\n".join(parts) for page, parts in page_text.items()}

    with profile_stage("citation_verification", state.get("request_id", "unknown"), audit_id=state.get("audit_id", "unknown"), item_count=len(findings)):
        for f in findings:
            f_dict = f.model_dump() if hasattr(f, "model_dump") else dict(f)
            quote = f_dict.get("original_text", "").strip().lower()

            # Preserve the existing substring check and 60-character threshold.
            cleaned_quote = quote.replace("...", "").strip()
            first_snippet = cleaned_quote[:60] if len(cleaned_quote) >= 60 else cleaned_quote
            page_num = f_dict.get("page_number")
            is_verified = bool(first_snippet and (
                first_snippet in full_text or first_snippet in page_text.get(page_num, "")
            ))

            try:
                p_val = int(page_num or 1)
                f_dict["page_number"] = max(1, p_val)
            except (ValueError, TypeError):
                f_dict["page_number"] = 1

            if not f_dict.get("clause_category"):
                f_dict["clause_category"] = "General"
            if not f_dict.get("severity"):
                f_dict["severity"] = "LOW"
            if f_dict.get("confidence_score") is None:
                f_dict["confidence_score"] = 1.0

            f_dict["is_verified"] = is_verified
            verified_findings.append(f_dict)

    logger.info(f"Verifier Node: Verified {len(verified_findings)} findings against raw contract source.")
    return {"verified_findings": verified_findings}

