import pytest
import json
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.core.config import settings
from app.schemas.audit import ExtractedFinding
from app.services.agents.nodes import extractor as extractor_module
from app.services.agents.nodes.redline import redline_node
from app.services.agents.nodes.verifier import verifier_node
from app.core.observability import RequestObservabilityMiddleware


@pytest.mark.asyncio
async def test_extractor_keeps_successful_rule_when_another_rule_fails(monkeypatch):
    monkeypatch.setattr(settings, "GROQ_API_KEY", "test-key")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "EXTRACTION_MAX_RETRIES", 0)

    async def create(**kwargs):
        prompt = json.loads(kwargs["messages"][1]["content"])
        if prompt["rule_id"] == "rule_1:Failing":
            raise RuntimeError("simulated provider error")
        return ExtractedFinding(
            clause_category="Liability", severity="HIGH",
            original_text="The supplier has unlimited liability for all claims and losses.",
            page_number=2, playbook_rule="Limit liability", deviation_explanation="No cap",
            proposed_redline="Add a cap.", confidence_score=0.9,
        )

    client = type("Client", (), {"chat": type("Chat", (), {
        "completions": type("Completions", (), {"create": AsyncMock(side_effect=create)})()
    })()})()
    monkeypatch.setattr(extractor_module.llm_router, "get_structured_client", lambda: (client, "test-model"))

    result = await extractor_module.extractor_node({
        "playbook_rules": [
            {"category": "Liability", "standard_requirement": "Limit liability", "unacceptable_triggers": []},
            {"category": "Failing", "standard_requirement": "Review", "unacceptable_triggers": []},
        ],
        "retrieved_contexts": {
            "Liability": [{"content": "The supplier has unlimited liability for all claims and losses.", "page_number": 2}],
            "Failing": [{"content": "Some text", "page_number": 3}],
        },
    })

    assert len(result["extracted_findings"]) == 1
    assert result["extracted_findings"][0].clause_category == "Liability"
    assert result["failed_extraction_rules"] == ["Failing"]


@pytest.mark.asyncio
async def test_unverified_high_risk_finding_is_retained_as_potential_risk():
    finding = ExtractedFinding(
        clause_category="Liability", severity="HIGH",
        original_text="This quotation is not present in source text and should remain unverified.",
        page_number=4, playbook_rule="Limit liability", deviation_explanation="Potentially broad liability",
        proposed_redline="Add a cap.", confidence_score=0.6,
    )
    state = {
        "contract_text": "A different clause appears here.",
        "all_chunks": [{"page_number": 1, "content": "A different clause appears here."}],
        "extracted_findings": [finding],
        "playbook_name": "Test Playbook",
    }
    verified = await verifier_node(state)
    assert len(verified["verified_findings"]) == 1
    assert verified["verified_findings"][0]["is_verified"] is False

    risk = await redline_node({**state, **verified})
    assert risk["overall_risk_score"] == 0.0
    assert risk["potential_risk_score"] == 20.0
    assert risk["potential_risk_count"] == 1
    assert risk["risk_level"] == "LOW"
    assert risk["review_complete"] is False


@pytest.mark.asyncio
async def test_asgi_request_timing_includes_stream_body_lifetime(caplog):
    async def stream_app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"data: start\\n\\n", "more_body": True})
        await asyncio.sleep(0.03)
        await send({"type": "http.response.body", "body": b"data: end\\n\\n", "more_body": False})

    sent = []

    async def collect(message):
        sent.append(message)

    scope = {
        "type": "http", "method": "GET", "headers": [],
        "route": SimpleNamespace(path="/audit/{contract_id}/stream"), "state": {},
    }
    caplog.set_level(logging.INFO, logger="http")
    await RequestObservabilityMiddleware(stream_app)(scope, lambda: None, collect)

    record = next(record for record in caplog.records if record.name == "http" and record.msg == "request_completed")
    assert record.duration_ms >= 25
    assert record.stream_completed is True
    assert any(key == b"x-request-id" for key, _ in sent[0]["headers"])
