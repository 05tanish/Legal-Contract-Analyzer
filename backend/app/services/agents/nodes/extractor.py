import asyncio
import logging
import random
from typing import Any, Dict, Tuple

from app.core.config import settings
from app.core.llm_router import llm_router
from app.core.observability import profile_stage
from app.schemas.audit import ExtractedFinding
from app.services.agents.state import ContractAuditState

logger = logging.getLogger(__name__)


def _retryable(exc: Exception) -> bool:
    """Retry timeouts, provider rate limits, and transient server failures only."""
    status = getattr(exc, "status_code", None)
    return isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or status == 429 or (
        isinstance(status, int) and 500 <= status < 600
    )


async def _extractor_node(state: ContractAuditState) -> Dict[str, Any]:
    """Extract each playbook rule independently with bounded provider concurrency."""
    rules = state.get("playbook_rules", [])
    retrieved_contexts = state.get("retrieved_contexts", {})
    findings = []
    failed_rules = []
    has_api_keys = bool(settings.GROQ_API_KEY) or bool(
        settings.OPENAI_API_KEY and not settings.OPENAI_API_KEY.startswith("sk-your")
    ) or bool(settings.GEMINI_API_KEY)

    if has_api_keys:
        try:
            client, model_name = llm_router.get_structured_client()
        except Exception as exc:
            logger.warning("Structured LLM client unavailable (%s); using deterministic extraction", type(exc).__name__)
            has_api_keys = False

    if has_api_keys:
        semaphore = asyncio.Semaphore(max(1, settings.EXTRACTION_MAX_CONCURRENCY))

        async def extract_one(index: int, rule: dict) -> Tuple[int, Any, str | None]:
            category = rule.get("category", "")
            chunks = retrieved_contexts.get(category, [])
            if not chunks:
                return index, None, None
            context_blocks = "\n\n".join(
                f"[Page {c.get('page_number', 1)} | Section: {c.get('section_title', 'General')}]:\n"
                f"{c.get('parent_full_text', c.get('content', ''))}"
                for c in chunks
            )
            prompt = f"""You are a Senior Corporate Legal Counsel auditing a contract against our corporate playbook.
Rule Category: {category}
Our Standard Requirement: {rule.get('standard_requirement')}
Unacceptable Trigger Terms: {rule.get('unacceptable_triggers')}
Default Severity if Violated: {rule.get('severity_if_violated')}

Review the contract excerpts below. If there is a violation or deviation, extract it strictly using the schema.
You MUST provide an exact VERBATIM quote from the text. Do not paraphrase the quoted text.
If the contract is compliant or silent, mark severity as 'ACCEPTABLE' or 'LOW'.

Contract Excerpts:
{context_blocks}
"""
            async with semaphore:
                for attempt in range(max(0, settings.EXTRACTION_MAX_RETRIES) + 1):
                    try:
                        with profile_stage(
                            "extraction_llm_request", state.get("request_id", "unknown"),
                            audit_id=state.get("audit_id", "unknown"), model=model_name,
                            request_count=1,
                        ):
                            async with asyncio.timeout(max(1.0, settings.EXTRACTION_TIMEOUT_SECONDS)):
                                result = await client.chat.completions.create(
                                    model=model_name,
                                    response_model=ExtractedFinding,
                                    messages=[
                                        {"role": "system", "content": "You are a precise corporate legal compliance auditor. Output strictly formatted JSON."},
                                        {"role": "user", "content": prompt},
                                    ],
                                    temperature=0.1,
                                )
                        return index, result, None
                    except Exception as exc:
                        if attempt < settings.EXTRACTION_MAX_RETRIES and _retryable(exc):
                            await asyncio.sleep(min(4.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.2))
                            continue
                        return index, None, type(exc).__name__
            return index, None, "unknown"

        # gather preserves input order; one rule's failure does not cancel peers.
        results = await asyncio.gather(*(extract_one(i, rule) for i, rule in enumerate(rules)))
        for index, finding, error_type in results:
            if finding is not None:
                findings.append(finding)
            elif error_type:
                failed_rules.append(rules[index].get("category", f"rule_{index}"))
                logger.warning("LLM extraction failed for playbook rule %s (%s)", index, error_type)
        attempted_rule_count = sum(bool(retrieved_contexts.get(rule.get("category", ""), [])) for rule in rules)
        if attempted_rule_count and len(failed_rules) >= attempted_rule_count:
            raise RuntimeError("All contract extraction requests failed; audit cannot be marked complete")

    if not has_api_keys:
        # Deterministic fallback remains available when no provider is configured.
        for rule in rules:
            category = rule.get("category", "")
            chunks = retrieved_contexts.get(category, [])
            triggers = [str(t).lower() for t in rule.get("unacceptable_triggers", [])]
            matched_chunk = None
            matched_trigger = None
            for chunk in chunks:
                text_lower = chunk.get("content", "").lower()
                for trigger in triggers:
                    if trigger in text_lower:
                        matched_chunk, matched_trigger = chunk, trigger
                        break
                if matched_chunk:
                    break
            if matched_chunk:
                content = matched_chunk["content"]
                findings.append(ExtractedFinding(
                    clause_category=category,
                    severity=rule.get("severity_if_violated", "HIGH"),
                    original_text=content[:300] + ("..." if len(content) > 300 else ""),
                    page_number=matched_chunk["page_number"],
                    section_reference=matched_chunk.get("section_title") or f"Page {matched_chunk['page_number']}",
                    playbook_rule=rule.get("standard_requirement", ""),
                    deviation_explanation=f"Contract contains non-standard language matching trigger: '{matched_trigger}'.",
                    proposed_redline=rule.get("fallback_recommendation", "Align with standard corporate playbook wording."),
                    confidence_score=0.92,
                ))
            elif chunks:
                top_chunk = chunks[0]
                content = top_chunk["content"]
                findings.append(ExtractedFinding(
                    clause_category=category,
                    severity="ACCEPTABLE",
                    original_text=content[:200] + ("..." if len(content) > 200 else ""),
                    page_number=top_chunk["page_number"],
                    section_reference=top_chunk.get("section_title") or f"Page {top_chunk['page_number']}",
                    playbook_rule=rule.get("standard_requirement", ""),
                    deviation_explanation="Standard compliant clause identified.",
                    proposed_redline="No amendment required.",
                    confidence_score=0.88,
                ))

    if failed_rules:
        logger.warning(
            "extraction_rules_failed",
            extra={"request_id": state.get("request_id", "unknown"), "audit_id": state.get("audit_id", "unknown"), "failed_rules": failed_rules},
        )
    return {"extracted_findings": findings, "failed_extraction_rules": failed_rules}


async def extractor_node(state: ContractAuditState) -> Dict[str, Any]:
    with profile_stage(
        "extraction_total", state.get("request_id", "unknown"),
        audit_id=state.get("audit_id", "unknown"), item_count=len(state.get("playbook_rules", [])),
    ):
        return await _extractor_node(state)
