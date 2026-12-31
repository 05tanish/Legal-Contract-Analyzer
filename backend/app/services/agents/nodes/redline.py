import logging
from typing import Any

from app.core.observability import profile_stage
from app.services.agents.state import ContractAuditState

logger = logging.getLogger(__name__)

WEIGHTS = {"CRITICAL": 35.0, "HIGH": 20.0, "MEDIUM": 10.0, "LOW": 5.0, "ACCEPTABLE": 0.0}


async def redline_node(state: ContractAuditState):
    with profile_stage("risk_calculation", state.get("request_id", "unknown"),
                       audit_id=state.get("audit_id", "unknown"),
                       item_count=len(state.get("verified_findings", []))):
        return _calculate_risk(state)


def _calculate_risk(state):
    findings = state.get("verified_findings", [])
    confirmed = [finding for finding in findings if finding.get("is_verified") is True
                 and finding.get("analysis_method", "llm") == "llm"]
    potential = [finding for finding in findings if (finding.get("is_verified") is not True
                 or finding.get("analysis_method", "llm") != "llm")
                 and str(finding.get("severity", "LOW")).upper() != "ACCEPTABLE"]

    def raw_score(items):
        return min(100.0, round(sum(WEIGHTS.get(str(f.get("severity", "LOW")).upper(), 5.0)
                                   for f in items), 1))

    confirmed_score = raw_score(confirmed)
    potential_score = raw_score(potential)
    critical_count = sum(str(f.get("severity", "")).upper() == "CRITICAL" for f in confirmed)
    high_count = sum(str(f.get("severity", "")).upper() == "HIGH" for f in confirmed)
    if confirmed_score >= 60 or critical_count:
        level = "CRITICAL"
    elif confirmed_score >= 35 or high_count:
        level = "HIGH"
    elif confirmed_score >= 15:
        level = "MEDIUM"
    else:
        level = "LOW"

    coverage = state.get("audit_coverage", {})
    retrieval_meta = state.get("retrieval_fallback_meta", {})
    rule_outcomes = state.get("extraction_rule_outcomes", [])
    failed_rules = state.get("failed_extraction_rules", [])

    rules_complete = bool(coverage.get("rules_complete", coverage.get("complete", False)))
    degraded_rules = int(coverage.get("degraded_rules", retrieval_meta.get("degraded_rule_count", 0)) or 0)
    bm25_fallback_rules = list(
        coverage.get("bm25_fallback_rules") or retrieval_meta.get("bm25_fallback_rules") or []
    )
    degraded = bool(coverage.get("degraded", False) or retrieval_meta.get("degraded", False) or degraded_rules > 0)

    incomplete = (not rules_complete) or degraded or any(
        finding.get("is_verified") is not True
        and str(finding.get("severity", "LOW")).upper() != "ACCEPTABLE"
        for finding in findings
    )
    if not coverage and rule_outcomes:
        incomplete = degraded or any(
            outcome.get("status") not in ("EXTRACTED", "NO_RELEVANT_EVIDENCE")
            for outcome in rule_outcomes
        )
    parts = [
        f"Contract audit reviewed the '{state.get('playbook_name', 'Standard Playbook')}' benchmark.",
        f"Confirmed risk: {level} (score {confirmed_score}/100) based only on evidence verified on the cited page.",
        f"Potential unverified indicators: {len(potential)} finding(s), separate potential score {potential_score}/100; these are not confirmed risks.",
        f"Detected {critical_count} verified Critical and {high_count} verified High-risk deviations.",
    ]
    if incomplete:
        parts.append(
            "REVIEW INCOMPLETE: one or more playbook rules were not fully reviewed. "
            "The confirmed score is not a safety assessment and may understate contract risk."
        )
    if degraded:
        parts.append(
            f"DEGRADED RETRIEVAL: dense vector search was unavailable for {max(degraded_rules, len(bm25_fallback_rules))} rule(s); "
            "BM25 lexical fallback was used."
        )
    if failed_rules:
        parts.append(f"Retrieval or extraction failed for {len(failed_rules)} rule(s).")
    actions = [f for f in confirmed if str(f.get("severity", "")).upper() in ("CRITICAL", "HIGH")]
    if actions:
        parts.append("Top verified negotiation actions:")
        parts.extend(f"{idx}. {f.get('clause_category')}: {f.get('deviation_explanation')} (Page {f.get('page_number')})"
                     for idx, f in enumerate(actions[:3], 1))
    elif potential:
        parts.append("Unverified potential findings require review before relying on this score.")

    verification_counts: dict[str, int] = {}
    findings_by_category: dict[str, list[dict[str, Any]]] = {}
    for finding in findings:
        vstatus = str(finding.get("verification_status") or "UNVERIFIED")
        verification_counts[vstatus] = verification_counts.get(vstatus, 0) + 1
        cat_key = str(finding.get("clause_category") or "").casefold()
        findings_by_category.setdefault(cat_key, []).append(finding)

    enriched_outcomes = []
    for outcome in coverage.get("rule_outcomes", []):
        cat_key = str(outcome.get("category") or "").casefold()
        matched_findings = findings_by_category.get(cat_key, [])
        verified_count = sum(
            1 for f in matched_findings
            if f.get("is_verified") is True and f.get("analysis_method", "llm") == "llm"
        )
        unverified_count = len(matched_findings) - verified_count
        enriched_outcomes.append({
            **outcome,
            "findings_count": len(matched_findings),
            "verified_findings_count": verified_count,
            "unverified_findings_count": unverified_count,
            "verification_statuses": sorted({
                str(f.get("verification_status") or "UNVERIFIED") for f in matched_findings
            }),
        })

    final_coverage = dict(coverage)
    final_coverage["rules_complete"] = rules_complete
    final_coverage["complete"] = not incomplete
    final_coverage["degraded"] = degraded
    final_coverage["degraded_rules"] = max(degraded_rules, len(bm25_fallback_rules))
    final_coverage["bm25_fallback_rules"] = bm25_fallback_rules
    final_coverage["verified_findings"] = len(confirmed)
    final_coverage["unverified_findings"] = len(potential)
    final_coverage["verification_counts"] = verification_counts
    final_coverage["error_breakdown"] = dict(coverage.get("error_breakdown") or {})
    final_coverage["total_retries"] = int(coverage.get("total_retries") or 0)
    final_coverage["routing_trace"] = list(state.get("routing_trace") or coverage.get("routing_trace") or [])
    if enriched_outcomes:
        final_coverage["rule_outcomes"] = enriched_outcomes

    return {
        "overall_risk_score": confirmed_score,
        "potential_risk_score": potential_score,
        "potential_risk_count": len(potential),
        "risk_level": level,
        "review_complete": not incomplete,
        "audit_coverage": final_coverage,
        "executive_summary": "\n".join(parts),
    }
