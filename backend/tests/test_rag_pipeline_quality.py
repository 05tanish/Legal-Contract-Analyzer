import pytest

from app.core.config import settings
from app.schemas.audit import ExtractedFinding
from app.services.agents.nodes import extractor as extractor_module
from app.services.agents.nodes.retriever import retriever_node
from app.services.agents.nodes.verifier import verifier_node
from app.services.agents.nodes.redline import redline_node
from app.services.rag.hybrid_search import HybridSearchEngine, tokenize_legal_text
from app.services.rag.reranker import legal_reranker


def test_legal_tokenizer_preserves_section_and_clause_identifiers():
    tokens = tokenize_legal_text("SECTION 73—Article 21 and clause 12.3; 73-A")
    assert {"73", "21", "12.3", "73-a"}.issubset(set(tokens))
    assert set(tokenize_legal_text("Article 21")) & set(tokenize_legal_text("article-21")) == {"article", "21"}


def test_rrf_deduplicates_without_mutating_inputs_and_is_stable():
    dense = [{"chunk_id": "c1", "content": "dense"}, {"chunk_id": "c1", "content": "duplicate"}]
    sparse = [{"chunk_id": "c1", "content": "sparse"}, {"chunk_id": "c2", "content": "other"}]
    fused = HybridSearchEngine.reciprocal_rank_fusion(dense, sparse)
    assert [item["chunk_id"] for item in fused] == ["c1", "c2"]
    assert "rrf_score" not in dense[0]
    assert "chunk_id" not in dense[0] or dense[0]["chunk_id"] == "c1"
    assert fused[0]["rrf_score"] > fused[1]["rrf_score"]


def test_sparse_index_exact_legal_number_retrieval():
    chunks = [
        {"id": "a", "content": "Indemnity obligations are described here.", "page_number": 1},
        {"id": "b", "content": "Under Section 73, damages may be claimed.", "page_number": 2},
    ]
    candidates, bm25 = HybridSearchEngine.build_sparse_index(chunks)
    scores = bm25.get_scores(tokenize_legal_text("Section 73"))
    assert candidates[max(range(len(scores)), key=lambda i: scores[i])]["id"] == "b"
    assert HybridSearchEngine.build_sparse_index([]) == ([], None)


def test_reranker_downweights_common_words_and_preserves_ties():
    candidates = [
        {"chunk_id": "common", "content": "the agreement and parties shall do things", "rrf_score": 0.02},
        {"chunk_id": "exact", "content": "Section 73 damages under this agreement", "rrf_score": 0.02},
    ]
    result = legal_reranker.rerank("Section 73 under the agreement", candidates, top_n=2)
    assert result[0]["chunk_id"] == "exact"
    assert legal_reranker.rerank("query", [], 5) == []


@pytest.mark.asyncio
async def test_retriever_records_duplicate_categories_and_isolates_rule_failures(monkeypatch):
    monkeypatch.setattr(settings, "RETRIEVAL_MAX_CONCURRENCY", 1)
    engine = type("Engine", (), {})()
    engine.build_sparse_index = lambda chunks: (chunks, None)
    calls = []

    async def search(query, **kwargs):
        calls.append(query)
        if "second" in query:
            raise TimeoutError("private detail not logged")
        return [{"chunk_id": "c", "content": "quoted clause", "page_number": 1}]

    engine.search = search
    monkeypatch.setattr("app.services.agents.nodes.retriever.hybrid_search_engine", engine)
    outcomes = await retriever_node({
        "contract_id": "contract", "all_chunks": [], "parent_chunks_map": {},
        "playbook_rules": [
            {"category": "Duplicate", "standard_requirement": "first"},
            {"category": "Duplicate", "standard_requirement": "second"},
        ],
    })
    assert [item["status"] for item in outcomes["retrieval_rule_outcomes"]] == ["SUCCESS", "FAILED"]
    assert len(outcomes["retrieved_contexts"]) >= 2


@pytest.mark.asyncio
async def test_extractor_does_not_treat_empty_or_no_trigger_as_compliance(monkeypatch):
    monkeypatch.setattr(settings, "GROQ_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    result = await extractor_module.extractor_node({
        "playbook_rules": [{"category": "Liability", "unacceptable_triggers": ["unlimited"]}],
        "retrieval_rule_outcomes": [{"rule_id": "rule_0:Liability", "category": "Liability",
                                     "status": "SUCCESS", "chunks": [{"content": "Liability is capped."}]}],
    })
    assert result["extracted_findings"] == []
    assert result["extraction_rule_outcomes"][0]["status"] == "NOT_REVIEWED"
    assert result["audit_coverage"]["complete"] is False


@pytest.mark.asyncio
async def test_deterministic_trigger_is_a_potential_finding_not_review_complete(monkeypatch):
    monkeypatch.setattr(settings, "GROQ_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    result = await extractor_module.extractor_node({
        "playbook_rules": [{"category": "Liability", "unacceptable_triggers": ["unlimited"],
                            "severity_if_violated": "HIGH"}],
        "retrieval_rule_outcomes": [{"rule_id": "rule_0:Liability", "category": "Liability",
                                     "status": "SUCCESS", "chunks": [{"content": "Supplier has unlimited liability.", "page_number": 1}]}],
    })
    assert result["extracted_findings"][0].analysis_method == "deterministic_trigger"
    assert result["extraction_rule_outcomes"][0]["status"] == "NOT_REVIEWED"
    verified = await verifier_node({"all_chunks": [{"page_number": 1, "content": "Supplier has unlimited liability."}],
                                    "extracted_findings": result["extracted_findings"]})
    assert verified["verified_findings"][0]["is_verified"] is False


@pytest.mark.asyncio
async def test_verifier_checks_full_quote_on_correct_page_and_preserves_evidence():
    exact = "The receiving party shall protect confidential information for three years after disclosure."
    fabricated_tail = "The receiving party shall protect confidential information for three years after disclosure and pay a penalty."
    result = await verifier_node({
        "contract_text": "",
        "all_chunks": [{"page_number": 1, "content": exact}, {"page_number": 2, "content": "Other language."}],
        "extracted_findings": [
            ExtractedFinding(clause_category="Term", severity="HIGH", original_text=exact,
                             page_number=1, playbook_rule="x", deviation_explanation="y", proposed_redline="z"),
            ExtractedFinding(clause_category="Term", severity="HIGH", original_text=fabricated_tail,
                             page_number=1, playbook_rule="x", deviation_explanation="y", proposed_redline="z"),
        ],
    })
    assert result["verified_findings"][0]["verification_status"] == "VERIFIED_EXACT"
    assert result["verified_findings"][0]["matched_source_evidence"] == exact
    assert result["verified_findings"][1]["is_verified"] is False


@pytest.mark.asyncio
async def test_verifier_normalizes_pdf_whitespace_and_rejects_wrong_page_and_ellipsis():
    quote = "This agreement is governed by Section 73 of the Act."
    result = await verifier_node({
        "total_pages": 3,
        "all_chunks": [
            {"page_number": 2, "content": "Unrelated text on the cited page."},
            {"page_number": 3, "content": "This agreement is governed by Section\n73 of the Act."},
        ],
        "extracted_findings": [
            ExtractedFinding(clause_category="Law", severity="HIGH", original_text=quote,
                             page_number=3, playbook_rule="x", deviation_explanation="y", proposed_redline="z"),
            ExtractedFinding(clause_category="Law", severity="HIGH", original_text=quote,
                             page_number=2, playbook_rule="x", deviation_explanation="y", proposed_redline="z"),
            ExtractedFinding(clause_category="Law", severity="HIGH", original_text=quote + "...",
                             page_number=3, playbook_rule="x", deviation_explanation="y", proposed_redline="z"),
        ],
    })
    findings = result["verified_findings"]
    assert findings[0]["verification_status"] == "VERIFIED_NORMALIZED"
    assert findings[1]["verification_status"] == "INVALID_PAGE"
    assert findings[2]["verification_status"] == "INSUFFICIENT_EVIDENCE"


@pytest.mark.asyncio
async def test_fuzzy_quote_is_never_marked_as_verified():
    quote = "The receiving party shall protect confidential information for three years following disclosure to the receiving party."
    source = "The receiving party shall protect confidential information for three years following the disclosure to the receiving party."
    finding = ExtractedFinding(clause_category="Term", severity="HIGH", original_text=quote,
                               page_number=1, playbook_rule="x", deviation_explanation="y", proposed_redline="z")
    result = await verifier_node({"all_chunks": [{"page_number": 1, "content": source}], "extracted_findings": [finding]})
    verified = result["verified_findings"][0]
    assert verified["verification_status"] == "VERIFIED_FUZZY"
    assert verified["is_verified"] is False


@pytest.mark.asyncio
async def test_risk_separates_verified_and_unverified_and_marks_incomplete():
    result = await redline_node({
        "verified_findings": [
            {"severity": "HIGH", "is_verified": True, "clause_category": "Verified", "page_number": 1},
            {"severity": "CRITICAL", "is_verified": False, "clause_category": "Potential", "page_number": 2},
        ],
        "audit_coverage": {"total_rules": 3, "unreviewed_rules": 1, "complete": False},
    })
    assert result["overall_risk_score"] == 20.0
    assert result["potential_risk_score"] == 35.0
    assert result["potential_risk_count"] == 1
    assert result["review_complete"] is False
    assert "not a safety assessment" in result["executive_summary"]
