import logging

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
    rule_outcomes = state.get("extraction_rule_outcomes", [])
    failed_rules = state.get("failed_extraction_rules", [])
    incomplete = not coverage.get("complete", False) or any(
        finding.get("is_verified") is not True
        and str(finding.get("severity", "LOW")).upper() != "ACCEPTABLE"
        for finding in findings
    )
    if not coverage and rule_outcomes:
        incomplete = any(outcome.get("status") not in ("EXTRACTED", "NO_RELEVANT_EVIDENCE")
                         for outcome in rule_outcomes)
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
    if failed_rules:
        parts.append(f"Retrieval or extraction failed for {len(failed_rules)} rule(s).")
    actions = [f for f in confirmed if str(f.get("severity", "")).upper() in ("CRITICAL", "HIGH")]
    if actions:
        parts.append("Top verified negotiation actions:")
        parts.extend(f"{idx}. {f.get('clause_category')}: {f.get('deviation_explanation')} (Page {f.get('page_number')})"
                     for idx, f in enumerate(actions[:3], 1))
    elif potential:
        parts.append("Unverified potential findings require review before relying on this score.")

    final_coverage = dict(coverage)
    final_coverage["rules_complete"] = coverage.get("complete", False)
    final_coverage["complete"] = not incomplete
    final_coverage["unverified_findings"] = len(potential)

    return {
        "overall_risk_score": confirmed_score,
        "potential_risk_score": potential_score,
        "potential_risk_count": len(potential),
        "risk_level": level,
        "review_complete": not incomplete,
        "audit_coverage": final_coverage,
        "executive_summary": "\n".join(parts),
    }
