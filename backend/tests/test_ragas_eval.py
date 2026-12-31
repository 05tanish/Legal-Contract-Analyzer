from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from evals import run_ragas_eval
from evals.dataset import (
    DEFAULT_DATASET_PATH,
    DatasetValidationError,
    load_benchmark_dataset,
    validate_benchmark_payload,
)
from evals.metrics import (
    cohens_kappa,
    compute_evidence_metrics,
    compute_multilabel_metrics,
    compute_risk_severity_metrics,
    deterministic_context_precision_at_k,
    deterministic_context_recall_from_text,
    estimate_cost_usd,
    mrr_score,
    ndcg_at_k,
    recall_at_k,
)


def test_benchmark_dataset_loads_and_covers_all_required_clause_types():
    bm = load_benchmark_dataset(DEFAULT_DATASET_PATH)
    assert bm.dataset_version == "1.0.0"
    assert bm.lawyer_reviewed is False
    categories = {c["cuad_category_id"] for c in bm.cases}
    required = {
        "governing_law",
        "confidentiality",
        "cap_on_liability",
        "uncapped_liability",
        "indemnity",
        "termination_for_convenience",
        "non_compete",
        "no_solicit_of_employees",
        "dispute_resolution",
    }
    assert required.issubset(categories)


def test_validate_benchmark_fails_on_missing_required_fields():
    bm = load_benchmark_dataset(DEFAULT_DATASET_PATH)
    bad = json.loads(Path(DEFAULT_DATASET_PATH).read_text(encoding="utf-8"))
    del bad["cases"][0]["ground_truth_evidence"]
    with pytest.raises(DatasetValidationError, match="ground_truth_evidence"):
        validate_benchmark_payload(bad, bm.contracts)

    bad2 = json.loads(Path(DEFAULT_DATASET_PATH).read_text(encoding="utf-8"))
    bad2["cases"][0]["expected_page_number"] = 999
    with pytest.raises(DatasetValidationError, match="exceeds contract"):
        validate_benchmark_payload(bad2, bm.contracts)


def test_retrieval_metric_calculations_and_empty_results():
    rel = {"c2", "c4"}
    retrieved = ["c1", "c2", "c3", "c4"]
    assert recall_at_k(rel, retrieved, 2) == 0.5
    assert recall_at_k(rel, retrieved, 4) == 1.0
    assert mrr_score(rel, retrieved) == 0.5
    assert math.isclose(ndcg_at_k(rel, retrieved, 4), (1 / math.log2(3) + 1 / math.log2(5)) / (1 + 1 / math.log2(3)), rel_tol=1e-6)
    assert math.isclose(deterministic_context_precision_at_k(rel, retrieved, 4), (0.5 + 0.5) / 2, rel_tol=1e-6)
    assert deterministic_context_recall_from_text(["foo bar baz"], "foo bar qux") == pytest.approx(2 / 3)

    # Empty retrieval edge cases
    assert recall_at_k(rel, [], 3) == 0.0
    assert mrr_score(rel, []) == 0.0
    assert ndcg_at_k(rel, [], 3) == 0.0
    assert deterministic_context_precision_at_k(rel, [], 3) == 0.0
    assert deterministic_context_recall_from_text([], "foo bar") == 0.0


def test_clause_detection_and_risk_metrics_and_kappa():
    cls_metrics = compute_multilabel_metrics(
        [{"a", "b"}, {"b"}],
        [{"a"}, {"b", "c"}],
        labels=["a", "b", "c"],
    )
    assert cls_metrics["per_category"]["a"]["tp"] == 1
    assert cls_metrics["per_category"]["b"]["fn"] == 1
    assert cls_metrics["per_category"]["c"]["fp"] == 1
    assert cls_metrics["confusion_matrices_ovr"]["c"] == [[1, 1], [0, 0]]

    risk = compute_risk_severity_metrics(
        ["CRITICAL", "HIGH", "ACCEPTABLE"],
        ["CRITICAL", "MEDIUM", "ACCEPTABLE"],
        secondary_reviewer_labels=["CRITICAL", "HIGH", "ACCEPTABLE"],
    )
    assert risk["score_type"] == "heuristic_weighted_sum_not_probability"
    assert risk["severity_accuracy"] == pytest.approx(2 / 3, abs=1e-4)
    assert risk["reviewer_agreement"]["status"] == "calculated"
    assert risk["reviewer_agreement"]["cohens_kappa"] == 1.0
    assert cohens_kappa(["HIGH", "LOW"], ["HIGH", "LOW"]) == 1.0

    risk_no_sec = compute_risk_severity_metrics(["HIGH"], ["HIGH"], secondary_reviewer_labels=[None])
    assert risk_no_sec["reviewer_agreement"]["status"] == "skipped"
    assert risk_no_sec["reviewer_agreement"]["cohens_kappa"] is None


def test_evidence_metrics_never_count_fuzzy_as_verified():
    records = [
        {"verification_status": "VERIFIED_EXACT", "is_verified": True, "document_match_found": True,
         "predicted_page": 1, "expected_page": 1, "expected_severity": "HIGH", "predicted_severity": "HIGH"},
        {"verification_status": "VERIFIED_FUZZY", "is_verified": True, "document_match_found": True,
         "predicted_page": 2, "expected_page": 2, "expected_severity": "ACCEPTABLE", "predicted_severity": "MEDIUM"},
        {"verification_status": "UNVERIFIED", "is_verified": False, "document_match_found": False,
         "predicted_page": 3, "expected_page": 4, "expected_severity": "CRITICAL", "predicted_severity": "CRITICAL"},
    ]
    ev = compute_evidence_metrics(records)
    assert ev["exact_evidence_match_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert ev["fuzzy_only_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert ev["verified_evidence_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert ev["unverified_finding_rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert ev["unsupported_finding_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert ev["false_positive_rate"] == 1.0
    assert ev["correct_page_attribution_rate"] == pytest.approx(2 / 3, abs=1e-4)

    skipped_ev = compute_evidence_metrics([
        {"verification_status": "MISSING_FINDING", "is_verified": False, "document_match_found": False,
         "predicted_page": None, "expected_page": 1, "expected_severity": "ACCEPTABLE", "predicted_severity": None}
    ])
    assert skipped_ev["status"] == "skipped"
    assert skipped_ev["verified_evidence_rate"] is None
    assert skipped_ev["false_positive_rate"] is None
    assert skipped_ev["missing_findings_count"] == 1


def test_cost_estimation_returns_none_for_unknown_models():
    assert estimate_cost_usd("gpt-4o-mini", 1_000_000, 1_000_000) == pytest.approx(0.75)
    assert estimate_cost_usd("unknown-model", 1000, 1000) is None


@pytest.mark.asyncio
async def test_run_ragas_metrics_reports_provider_failure_without_fabricating_scores(monkeypatch):
    class QuotaErr(Exception):
        status_code = 429
        code = "insufficient_quota"

    class FailingMetric:
        def __init__(self, **_kw):
            pass

        async def ascore(self, **_kw):
            raise QuotaErr("You have no credits remaining.")

    import ragas.metrics.collections as rmc
    import ragas.llms as rllms
    import ragas.embeddings as remb

    monkeypatch.setattr(rmc, "Faithfulness", FailingMetric)
    monkeypatch.setattr(rmc, "AnswerRelevancy", FailingMetric)
    monkeypatch.setattr(rmc, "ContextPrecisionWithReference", FailingMetric)
    monkeypatch.setattr(rmc, "ContextRecall", FailingMetric)
    monkeypatch.setattr(rllms, "llm_factory", lambda **_kw: object())
    monkeypatch.setattr(remb, "embedding_factory", lambda *_a, **_kw: object())
    monkeypatch.setattr(run_ragas_eval, "_select_ragas_llm_client", lambda: ("openai", "gpt-4o-mini", object()))

    from app.core.config import settings
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-valid")

    out = await run_ragas_eval._run_ragas_metrics(
        [{"case_id": "c1", "user_input": "q", "retrieved_contexts": ["ctx"], "reference": "ref", "response": "resp"}],
        skip_ragas=False,
    )
    for name in ("faithfulness", "answer_relevancy", "context_precision_with_reference", "context_recall"):
        assert out["metrics"][name]["status"] == "failed"
        assert out["metrics"][name]["score"] is None
        assert "insufficient_quota" in out["metrics"][name]["reason"]


@pytest.mark.asyncio
async def test_run_evaluation_is_reproducible_and_writes_json_csv_markdown(tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "bm25")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "GROQ_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")

    out1 = tmp_path / "run1"
    out2 = tmp_path / "run2"
    r1 = await run_ragas_eval.run_evaluation(output_dir=out1, skip_ragas=True, top_k=3)
    r2 = await run_ragas_eval.run_evaluation(output_dir=out2, skip_ragas=True, top_k=3)

    assert (out1 / "eval_results.json").is_file()
    assert (out1 / "eval_summary.csv").is_file()
    assert (out1 / "eval_report.md").is_file()

    # Retrieval metrics and classification scores must be deterministic across runs.
    assert r1["retrieval"]["strategies"]["bm25_only"]["summary"]["mrr"] == r2["retrieval"]["strategies"]["bm25_only"]["summary"]["mrr"]
    assert r1["retrieval"]["strategies"]["bm25_only"]["summary"]["recall_at_3"] == r2["retrieval"]["strategies"]["bm25_only"]["summary"]["recall_at_3"]
    assert r1["clause_detection"]["metrics"] == r2["clause_detection"]["metrics"]
    assert r1["ragas"]["metrics"]["faithfulness"]["status"] == "skipped"
    assert r1["ragas"]["metrics"]["faithfulness"]["score"] is None
    assert r1["retrieval"]["strategies"]["dense_only"]["status"] == "skipped"
