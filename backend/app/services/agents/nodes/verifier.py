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


def _join_overlapping_chunks(parts: list[tuple[int, str]], *, merge_overlap: bool) -> str:
    ordered = [
        re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "", content).split()
        for _, content in sorted(parts, key=lambda item: item[0])
    ]
    merged: list[str] = []
    for words in ordered:
        if not words:
            continue
        overlap = 0
        if merge_overlap and merged:
            cap = min(len(merged), len(words), 256)
            for size in range(cap, 0, -1):
                if merged[-size:] == words[:size]:
                    overlap = size
                    break
        merged.extend(words[overlap:])
    return " ".join(merged)


async def verifier_node(state: ContractAuditState):
    findings = state.get("extracted_findings", [])
    parent_page_parts: dict[int, list[tuple[int, str]]] = {}
    child_page_parts: dict[int, list[tuple[int, str]]] = {}
    for chunk in state.get("all_chunks", []):
        try:
            page = int(chunk.get("page_number"))
        except (TypeError, ValueError):
            continue
        target = parent_page_parts if chunk.get("is_parent", False) else child_page_parts
        target.setdefault(page, []).append((int(chunk.get("chunk_index", 0) or 0), str(chunk.get("content", ""))))
    # Parent chunks preserve source sequence without child overlap. Fall back
    # to child chunks and remove their shared word overlap when parents are absent.
    page_text = {}
    for page in parent_page_parts.keys() | child_page_parts.keys():
        if page in parent_page_parts:
            page_text[page] = _join_overlapping_chunks(parent_page_parts[page], merge_overlap=False)
        else:
            page_text[page] = _join_overlapping_chunks(child_page_parts[page], merge_overlap=True)
    sorted_pages = sorted(page_text)
    normalized_pages = {page: _normalize_evidence(page_text[page]) for page in sorted_pages}
    raw_page_sources = {
        page: [content for _, content in sorted(parent_page_parts.get(page) or child_page_parts.get(page, []), key=lambda item: item[0])]
        for page in sorted_pages
    }
    fallback_source = _normalize_evidence(state.get("contract_text", "")) if not normalized_pages else ""
    all_source = " ".join(normalized_pages[p] for p in sorted_pages if normalized_pages[p]) or fallback_source
    verified_findings = []
    document_matches: dict[str, tuple[bool, list[int]]] = {}
    fuzzy_matches: dict[tuple[str, int], tuple[float, str | None]] = {}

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
            try:
                total_pages = int(state.get("total_pages") or 0)
            except (TypeError, ValueError):
                total_pages = 0

            method, status, matched, confidence = "none", "UNVERIFIED", None, 0.0
            if not normalized_quote or "..." in normalized_quote or "…" in normalized_quote:
                status, method = "INSUFFICIENT_EVIDENCE", "quote_incomplete_or_empty"
                document_match, document_match_pages = False, []
            else:
                if normalized_quote not in document_matches:
                    matching_pages = [
                        page for page in sorted_pages
                        if normalized_quote in normalized_pages[page]
                    ]
                    in_all = bool(matching_pages) or (normalized_quote in all_source)
                    document_matches[normalized_quote] = (in_all, matching_pages)
                document_match, document_match_pages = document_matches[normalized_quote]

                if requested_page < 1 or (total_pages > 0 and requested_page > total_pages):
                    status, method = "INVALID_PAGE", "page_not_present_in_contract"
                else:
                    source_page = normalized_pages.get(requested_page)
                    if source_page is not None and any(
                        original_quote in source for source in raw_page_sources.get(requested_page, [])
                    ):
                        status, method, matched, confidence = "VERIFIED_EXACT", "exact_page_substring", original_quote, 1.0
                    elif source_page is not None and normalized_quote in source_page:
                        start = source_page.find(normalized_quote)
                        status, method, matched, confidence = "VERIFIED_NORMALIZED", "normalized_page_substring", source_page[start:start + len(normalized_quote)], 0.98
                    elif source_page is None and document_match:
                        # A document-wide match cannot establish the citation page.
                        status, method, matched = "UNVERIFIED", "document_match_page_index_unavailable", normalized_quote
                    elif source_page is None:
                        status, method = "UNVERIFIED", "source_page_text_unavailable"
                    else:
                        fuzzy_key = (normalized_quote, requested_page)
                        if fuzzy_key not in fuzzy_matches:
                            fuzzy_matches[fuzzy_key] = _fuzzy_match(normalized_quote, source_page)
                        ratio, fuzzy = fuzzy_matches[fuzzy_key]
                        if fuzzy:
                            status, method, matched, confidence = "VERIFIED_FUZZY", "bounded_sequence_match", fuzzy, round(ratio, 4)
                        elif document_match:
                            status, method = "INVALID_PAGE", "quote_found_on_different_page"
                        else:
                            status, method = "UNVERIFIED", "complete_quote_not_found_on_page"

            if not item.get("clause_category"):
                item["clause_category"] = "General"
            item["verification_status"] = status
            item["verification_method"] = method
            item["matched_source_evidence"] = matched
            item["verification_confidence"] = confidence
            item["document_match_found"] = document_match
            item["document_match_pages"] = document_match_pages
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
