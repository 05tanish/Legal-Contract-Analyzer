from app.services.agents.state import ContractAuditState
from typing import Dict, Any
import logging
from app.core.observability import profile_stage

logger = logging.getLogger(__name__)

async def triage_node(state: ContractAuditState) -> Dict[str, Any]:
    """
    Analyzes document header / first page to classify contract type (NDA, SaaS, MSA, Vendor).
    """
    with profile_stage("triage", state.get("request_id", "unknown"), audit_id=state.get("audit_id", "unknown")):
        text_sample = state.get("contract_text", "")[:3000].lower()
    
        contract_type = "COMMERCIAL_AGREEMENT"
        if "non-disclosure" in text_sample or "confidentiality agreement" in text_sample or "nda" in text_sample:
            contract_type = "NDA"
        elif "master services agreement" in text_sample or "msa" in text_sample:
            contract_type = "MSA"
        elif "software as a service" in text_sample or "saas" in text_sample:
            contract_type = "SAAS"
        elif "employment agreement" in text_sample:
            contract_type = "EMPLOYMENT"

    logger.info(f"Triage Node: Identified contract {state['contract_id']} as {contract_type}")
    return {"contract_type": contract_type}

