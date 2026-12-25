import difflib
import logging
import re
import unicodedata
from typing import Any

from app.core.observability import profile_stage
from app.services.agents.state import ContractAuditState

logger = logging.getLogger(__name__)


def _normalize_evidence(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("\u00ad", "")
    text = re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "", text)
    text = text.translate(str.maketrans({
        "“": '"', "”": '"', "„": '"', "’": "'", "‘": "'", "–": "-", "—": "-",
    }))
    return re.sub(r"\s+", " ", text).strip()


def _fuzzy_match(quote: str, page_text: str) -> tuple[float, str | None]:
    # Small bounded fallback. Fuzzy evidence remains unverified and is never
    # counted as confirmed risk. Short quotes are too easy to match by chance.
    if len(quote) < 80 or len(quote) > 1500 or len(page_text) > 20000 or "..." in quote:
        return 0.0, None
    window = min(len(page_text), int(len(quote) * 1.08) + 20)
    step = max(1, len(quote) // 4)
    best_score, best = 0.0, None
    for start in range(0, max(1, len(page_text) - len(quote) + step), step):
        candidate = page_text[start:start + window]
        if not candidate:
            continue
        score = difflib.SequenceMatcher(None, quote, candidate, autojunk=True).ratio()
        if score > best_score:
            best_score, best = score, candidate
    return best_score, best if best_score >= 0.96 else None


async def verifier_node(state: ContractAuditState):
    findings = state.get("extracted_findings", [])
    page_parts: dict[int, list[str]] = {}
    for chunk in state.get("all_chunks", []):
        if chunk.get("is_parent", False):
            continue
        try:
            page = int(chunk.get("page_number"))
        except (TypeError, ValueError):
            continue
        page_parts.setdefault(page, []).append(str(chunk.get("content", "")))
    page_text = {page: " ".join(parts) for page, parts in page_parts.items()}
    normalized_pages = {page: _normalize_evidence(text) for page, text in page_text.items()}
    all_source = _normalize_evidence(" ".join(page_text.values()) or state.get("contract_text", ""))
    verified_findings = []

    with profile_stage("citation_verification", state.get("request_id", "unknown"),
                       audit_id=state.get("audit_id", "unknown"), item_count=len(findings)):
        for finding in findings:
            item = finding.model_dump() if hasattr(finding, "model_dump") else dict(finding)
            original_quote = str(item.get("original_text") or "")
            normalized_quote = _normalize_evidence(original_quote)
            try:
                requested_page = int(item.get("page_number"))
            except (TypeError, ValueError):
                requested_page = -1

            method, status, matched, confidence = "none", "UNVERIFIED", None, 0.0
            if not normalized_quote or "..." in normalized_quote or "…" in normalized_quote:
                status, method = "INSUFFICIENT_EVIDENCE", "quote_incomplete_or_empty"
            elif requested_page < 1 or (normalized_pages and requested_page not in normalized_pages):
                status, method = "INVALID_PAGE", "page_not_present_in_contract"
            else:
                source_page = normalized_pages.get(requested_page)
                if source_page is not None and original_quote in page_text.get(requested_page, ""):
                    status, method, matched, confidence = "VERIFIED_EXACT", "exact_page_substring", original_quote, 1.0
                elif source_page is not None and normalized_quote in source_page:
                    start = source_page.find(normalized_quote)
                    status, method, matched, confidence = "VERIFIED_NORMALIZED", "normalized_page_substring", source_page[start:start + len(normalized_quote)], 0.98
                elif source_page is None and normalized_quote in all_source:
                    status, method, matched, confidence = "VERIFIED_NORMALIZED", "normalized_document_substring_page_unavailable", normalized_quote, 0.95
                elif source_page is not None:
                    ratio, fuzzy = _fuzzy_match(normalized_quote, source_page)
                    if fuzzy:
                        status, method, matched, confidence = "VERIFIED_FUZZY", "bounded_sequence_match", fuzzy, round(ratio, 4)
                    elif normalized_quote in all_source:
                        status, method = "INVALID_PAGE", "quote_found_on_different_page"
                    else:
                        status, method = "UNVERIFIED", "complete_quote_not_found_on_page"
                else:
                    status, method = "UNVERIFIED", "source_page_text_unavailable"

            if not item.get("clause_category"):
                item["clause_category"] = "General"
            item["verification_status"] = status
            item["verification_method"] = method
            item["matched_source_evidence"] = matched
            item["verification_confidence"] = confidence
            # Fuzzy resemblance is explicitly not confirmed evidence.
            item["is_verified"] = (
                status in ("VERIFIED_EXACT", "VERIFIED_NORMALIZED")
                and item.get("analysis_method", "llm") == "llm"
            )
            verified_findings.append(item)

    logger.info("citation_verification_completed", extra={
        "request_id": state.get("request_id", "unknown"), "audit_id": state.get("audit_id", "unknown"),
        "item_count": len(verified_findings),
        "verified_count": sum(f["is_verified"] for f in verified_findings),
    })
    return {"verified_findings": verified_findings}
