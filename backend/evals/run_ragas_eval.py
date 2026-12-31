"""Reproducible RAGAS, retrieval, clause detection, citation, and risk evaluation harness.

Reuses ContractIQ's actual ingestion, retrieval, reranking, clause detection, and
LangGraph audit nodes. Generates JSON, CSV, and Markdown reports without
fabricating skipped or failed metrics.

Usage:
    PYTHONPATH=backend backend/venv/bin/python backend/evals/run_ragas_eval.py
    PYTHONPATH=backend backend/venv/bin/python backend/evals/run_ragas_eval.py --skip-ragas
    PYTHONPATH=backend backend/venv/bin/python backend/evals/run_ragas_eval.py --dataset path/to/dataset.json --output-dir path/to/out
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import importlib.metadata
import json
import os
import platform
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Ensure backend root is importable when executed directly as a script.
_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from evals.dataset import (
    DEFAULT_DATASET_PATH,
    DatasetValidationError,
    LoadedBenchmark,
    load_benchmark_dataset,
    render_contract_to_pdf,
)
from evals.metrics import (
    SEVERITY_LABELS,
    compute_evidence_metrics,
    compute_multilabel_metrics,
    compute_risk_severity_metrics,
    deterministic_context_precision_at_k,
    deterministic_context_recall_from_text,
    estimate_cost_usd,
    identify_relevant_chunk_ids,
    mrr_score,
    ndcg_at_k,
    normalize_text,
    recall_at_k,
    summarize_retrieval_rows,
)

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parent / "reports"


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _safe_error_summary(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    msg = str(exc)
    if "insufficient_quota" in msg.lower() or "no credits remaining" in msg.lower():
        return f"{type(exc).__name__}: provider quota exhausted (insufficient_quota)"
    parts = [type(exc).__name__]
    if isinstance(status, int):
        parts.append(f"HTTP {status}")
    if code:
        parts.append(f"code={code}")
    return ": ".join(parts)


def _match_finding_to_case(
    findings: list[dict[str, Any]],
    case: dict[str, Any],
) -> dict[str, Any] | None:
    target_cat = normalize_text(case["expected_clause_category"])
    exact = [f for f in findings if normalize_text(str(f.get("clause_category", ""))) == target_cat]
    if exact:
        return exact[0]
    partial = [
        f for f in findings
        if target_cat in normalize_text(str(f.get("clause_category", "")))
        or normalize_text(str(f.get("clause_category", ""))) in target_cat
    ]
    return partial[0] if partial else None


def _prepare_in_memory_qdrant(collection_name: str, dimensions: int):
    from qdrant_client import QdrantClient
    from qdrant_client.http import models as qmodels

    client = QdrantClient(":memory:")
    client.create_collection(
        collection_name=collection_name,
        vectors_config=qmodels.VectorParams(size=dimensions, distance=qmodels.Distance.COSINE),
    )
    return client, qmodels


def _build_optional_cross_encoder(model_name: str | None) -> tuple[Any | None, str | None]:
    if not model_name:
        return None, "Cross-encoder comparison disabled (pass --cross-encoder-model to enable)."
    try:
        from sentence_transformers import CrossEncoder
    except Exception as exc:
        return None, f"sentence-transformers unavailable ({type(exc).__name__})."
    try:
        return CrossEncoder(model_name), None
    except Exception as exc:
        return None, f"Failed to load CrossEncoder '{model_name}' ({_safe_error_summary(exc)})."


def _bm25_retrieve(
    query: str,
    child_chunks: list[dict[str, Any]],
    bm25_index: Any,
    limit: int = 15,
) -> list[dict[str, Any]]:
    from app.services.rag.hybrid_search import tokenize_legal_text

    if bm25_index is None or not child_chunks:
        return []
    q_tokens = tokenize_legal_text(query)
    if not q_tokens:
        return []
    q_set = set(q_tokens)
    scores = bm25_index.get_scores(q_tokens)
    ranked = sorted(range(len(scores)), key=lambda i: float(scores[i]), reverse=True)[:limit]
    hits: list[dict[str, Any]] = []
    for idx in ranked:
        chunk = child_chunks[idx]
        c_tokens = set(tokenize_legal_text(chunk.get("content")))
        if q_set & c_tokens:
            hits.append({
                "chunk_id": str(chunk["id"]),
                "score": float(scores[idx]),
                "content": chunk["content"],
                "page_number": chunk["page_number"],
                "parent_id": chunk.get("parent_id"),
                "section_title": chunk.get("section_title"),
            })
    return hits


def _dense_retrieve(
    qdrant_client: Any,
    qmodels: Any,
    collection_name: str,
    query_vector: list[float],
    contract_id: str,
    limit: int = 15,
) -> list[dict[str, Any]]:
    query_filter = qmodels.Filter(must=[
        qmodels.FieldCondition(key="contract_id", match=qmodels.MatchValue(value=contract_id)),
        qmodels.FieldCondition(key="is_parent", match=qmodels.MatchValue(value=False)),
    ])
    points = qdrant_client.query_points(
        collection_name=collection_name,
        query=query_vector,
        query_filter=query_filter,
        limit=limit,
        with_payload=True,
    ).points
    return [
        {
            "chunk_id": str((hit.payload or {}).get("chunk_id", hit.id)),
            "score": float(hit.score),
            "content": (hit.payload or {}).get("content", ""),
            "page_number": (hit.payload or {}).get("page_number"),
            "parent_id": (hit.payload or {}).get("parent_id"),
            "section_title": (hit.payload or {}).get("section_title"),
        }
        for hit in points
    ]


def _score_retrieval_case(
    case: dict[str, Any],
    relevant_ids: set[str],
    hits: list[dict[str, Any]],
    k: int,
    latency_ms: float,
) -> dict[str, Any]:
    retrieved_ids = [str(h.get("chunk_id") or h.get("id") or "") for h in hits]
    retrieved_texts = [str(h.get("content", "")) for h in hits[:k]]
    top_page = int(hits[0]["page_number"]) if hits and hits[0].get("page_number") is not None else None
    top_page_matches = top_page == int(case["expected_page_number"])
    return {
        "case_id": case["case_id"],
        "contract_id": case["contract_id"],
        "relevant_count": len(relevant_ids),
        "retrieved_count": len(hits[:k]),
        "recall_at_k": recall_at_k(relevant_ids, retrieved_ids, k),
        "mrr": mrr_score(relevant_ids, retrieved_ids),
        "ndcg_at_k": ndcg_at_k(relevant_ids, retrieved_ids, k),
        "context_precision_proxy": deterministic_context_precision_at_k(relevant_ids, retrieved_ids, k),
        "context_recall_proxy": deterministic_context_recall_from_text(
            retrieved_texts, case["ground_truth_evidence"]
        ),
        "top_page": top_page,
        "expected_page": int(case["expected_page_number"]),
        "top_page_matches": top_page_matches,
        "latency_ms": round(latency_ms, 3),
    }


def _select_ragas_llm_client():
    """Select active OpenAI-compatible client from ContractIQ's llm_router."""
    from app.core.config import settings
    from app.core.llm_router import llm_router

    if settings.GROQ_API_KEY:
        return "groq", settings.DEFAULT_REASONING_LLM, llm_router.groq
    if settings.OPENAI_API_KEY and not settings.OPENAI_API_KEY.startswith("sk-your"):
        return "openai", settings.DEFAULT_FAST_LLM, llm_router.openai
    if settings.GEMINI_API_KEY:
        return "gemini", "gemini-1.5-flash", llm_router.gemini
    return None, None, None


async def _run_ragas_metrics(
    samples: list[dict[str, Any]],
    *,
    skip_ragas: bool = False,
) -> dict[str, Any]:
    """Execute genuine ragas==0.4.4 collections metrics, never fabricating skipped scores."""
    metric_names = ("faithfulness", "answer_relevancy", "context_precision_with_reference", "context_recall")
    result: dict[str, Any] = {
        "ragas_version": _package_version("ragas"),
        "judge_provider": None,
        "judge_model": None,
        "embedding_provider": None,
        "embedding_model": None,
        "dataset_schema": "ragas.EvaluationDataset / ragas.SingleTurnSample",
        "metrics": {},
        "per_case": [],
    }
    if skip_ragas:
        for name in metric_names:
            result["metrics"][name] = {
                "status": "skipped",
                "score": None,
                "reason": "Skipped via --skip-ragas flag.",
            }
        return result

    try:
        from ragas import EvaluationDataset, SingleTurnSample
        from ragas.embeddings import embedding_factory
        from ragas.llms import llm_factory
        from ragas.metrics.collections import (
            AnswerRelevancy,
            ContextPrecisionWithReference,
            ContextRecall,
            Faithfulness,
        )
    except Exception as exc:
        reason = f"RAGAS package unavailable ({_safe_error_summary(exc)})."
        for name in metric_names:
            result["metrics"][name] = {"status": "skipped", "score": None, "reason": reason}
        return result

    provider, model_name, raw_client = _select_ragas_llm_client()
    if not raw_client or not model_name:
        reason = "No LLM API key configured (set GROQ_API_KEY, OPENAI_API_KEY, or GEMINI_API_KEY)."
        for name in metric_names:
            result["metrics"][name] = {"status": "skipped", "score": None, "reason": reason}
        return result

    # Validate dataset schema using genuine RAGAS SingleTurnSample / EvaluationDataset.
    ragas_samples = [
        SingleTurnSample(
            user_input=s["user_input"],
            retrieved_contexts=s["retrieved_contexts"],
            response=s["response"],
            reference=s["reference"],
        )
        for s in samples
    ]
    _ = EvaluationDataset(samples=ragas_samples)

    result["judge_provider"] = provider
    result["judge_model"] = model_name

    from app.core.config import settings
    from app.core.llm_router import llm_router

    ragas_llm = llm_factory(model=model_name, provider="openai", client=raw_client)
    ragas_embeddings = None
    embed_skip_reason = None
    if settings.OPENAI_API_KEY and not settings.OPENAI_API_KEY.startswith("sk-your"):
        try:
            ragas_embeddings = embedding_factory(
                "openai",
                model=settings.DEFAULT_EMBEDDING_MODEL,
                client=llm_router.openai,
            )
            result["embedding_provider"] = "openai"
            result["embedding_model"] = settings.DEFAULT_EMBEDDING_MODEL
        except Exception as exc:
            embed_skip_reason = _safe_error_summary(exc)
    else:
        embed_skip_reason = "OPENAI_API_KEY not configured for AnswerRelevancy embeddings."

    metric_specs: list[tuple[str, Any | None, str | None]] = [
        ("faithfulness", Faithfulness(llm=ragas_llm), None),
        (
            "answer_relevancy",
            AnswerRelevancy(llm=ragas_llm, embeddings=ragas_embeddings) if ragas_embeddings else None,
            embed_skip_reason,
        ),
        ("context_precision_with_reference", ContextPrecisionWithReference(llm=ragas_llm), None),
        ("context_recall", ContextRecall(llm=ragas_llm), None),
    ]

    per_case_map: dict[str, dict[str, Any]] = {
        s["case_id"]: {"case_id": s["case_id"], "scores": {}, "errors": {}} for s in samples
    }

    for name, metric_obj, skip_reason in metric_specs:
        if metric_obj is None:
            result["metrics"][name] = {
                "status": "skipped",
                "score": None,
                "samples_scored": 0,
                "samples_failed": 0,
                "reason": skip_reason or "Missing required dependency or credential.",
            }
            continue

        scores: list[float] = []
        errors: list[str] = []
        for s in samples:
            try:
                if name == "faithfulness":
                    mr = await metric_obj.ascore(
                        user_input=s["user_input"],
                        response=s["response"],
                        retrieved_contexts=s["retrieved_contexts"],
                    )
                elif name == "answer_relevancy":
                    mr = await metric_obj.ascore(
                        user_input=s["user_input"],
                        response=s["response"],
                    )
                elif name == "context_precision_with_reference":
                    mr = await metric_obj.ascore(
                        user_input=s["user_input"],
                        reference=s["reference"],
                        retrieved_contexts=s["retrieved_contexts"],
                    )
                else:
                    mr = await metric_obj.ascore(
                        user_input=s["user_input"],
                        retrieved_contexts=s["retrieved_contexts"],
                        reference=s["reference"],
                    )
                val = float(mr.value)
                scores.append(val)
                per_case_map[s["case_id"]]["scores"][name] = round(val, 4)
            except Exception as exc:
                err_msg = _safe_error_summary(exc)
                errors.append(err_msg)
                per_case_map[s["case_id"]]["errors"][name] = err_msg
                # Stop burning quota/time across remaining samples after dead quota/auth errors.
                if "insufficient_quota" in err_msg or "HTTP 401" in err_msg or "HTTP 403" in err_msg:
                    for rem in samples[len(scores) + len(errors):]:
                        per_case_map[rem["case_id"]]["errors"][name] = err_msg
                        errors.append(err_msg)
                    break

        if scores:
            result["metrics"][name] = {
                "status": "calculated" if not errors else "partial",
                "score": round(statistics.mean(scores), 4),
                "samples_scored": len(scores),
                "samples_failed": len(errors),
                "reason": errors[0] if errors else None,
            }
        else:
            result["metrics"][name] = {
                "status": "failed",
                "score": None,
                "samples_scored": 0,
                "samples_failed": len(errors),
                "reason": errors[0] if errors else "No samples scored.",
            }

    result["per_case"] = list(per_case_map.values())
    return result


def _write_csv_summary(report: dict[str, Any], csv_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    for mode, data in report["retrieval"]["strategies"].items():
        if data.get("status") != "calculated":
            rows.append({
                "section": "retrieval", "name": mode, "metric": "status",
                "value": "", "status": data.get("status"), "detail": data.get("reason") or "",
            })
            continue
        for key, val in data["summary"].items():
            rows.append({
                "section": "retrieval", "name": mode, "metric": key,
                "value": val, "status": "calculated", "detail": "",
            })

    for metric_name, m in report["ragas"]["metrics"].items():
        rows.append({
            "section": "ragas", "name": metric_name, "metric": "mean_score",
            "value": "" if m["score"] is None else m["score"],
            "status": m["status"], "detail": m.get("reason") or "",
        })

    for key in ("micro_precision", "micro_recall", "micro_f1", "macro_precision", "macro_recall", "macro_f1"):
        rows.append({
            "section": "clause_detection", "name": report["clause_detection"]["detector_mode"],
            "metric": key, "value": report["clause_detection"]["metrics"][key],
            "status": "calculated", "detail": "",
        })

    for key, val in report["evidence_and_citations"].items():
        if key in ("status", "reason", "note"):
            continue
        rows.append({
            "section": "evidence_and_citations", "name": "verifier",
            "metric": key, "value": "" if val is None else val,
            "status": report["evidence_and_citations"].get("status", "calculated") if val is None else "calculated",
            "detail": report["evidence_and_citations"].get("reason", "") if val is None else "",
        })

    for key in ("severity_accuracy", "macro_f1"):
        val = report["risk_scoring"][key]
        rows.append({
            "section": "risk_scoring", "name": "heuristic_weighted_sum",
            "metric": key, "value": "" if val is None else val,
            "status": report["risk_scoring"].get("status", "calculated"),
            "detail": report["risk_scoring"].get("reason", "") if val is None else "",
        })
    ra = report["risk_scoring"]["reviewer_agreement"]
    rows.append({
        "section": "risk_scoring", "name": "reviewer_agreement",
        "metric": "cohens_kappa", "value": "" if ra.get("cohens_kappa") is None else ra["cohens_kappa"],
        "status": ra["status"], "detail": ra.get("reason") or "",
    })

    for stage, val in report["latency_and_cost"].items():
        rows.append({
            "section": "latency_and_cost", "name": stage,
            "metric": "value", "value": "" if val is None else val,
            "status": "skipped" if val is None else "calculated",
            "detail": "pricing_unavailable_or_not_run" if val is None else "",
        })

    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("section", "name", "metric", "value", "status", "detail"))
        writer.writeheader()
        writer.writerows(rows)


def _render_markdown_report(report: dict[str, Any]) -> str:
    meta = report["metadata"]
    k = report["retrieval"]["top_k"]
    lines = [
        "# ContractIQ Evaluation Report",
        "",
        f"- **Timestamp (UTC):** `{meta['timestamp_utc']}`",
        f"- **Dataset Version:** `{meta['dataset_version']}` (`lawyer_reviewed={meta['lawyer_reviewed']}`, source: `{meta['label_source']}`)",
        f"- **RAGAS Version:** `{report['ragas']['ragas_version']}`",
        f"- **Judge LLM:** `{report['ragas']['judge_provider']}` / `{report['ragas']['judge_model']}`",
        f"- **Clause Detector Mode:** `{report['clause_detection']['detector_mode']}` (`{report['clause_detection']['classifier_class']}`)",
        f"- **Python / Platform:** `{meta['python_version']}` / `{meta['platform']}`",
        "",
        "> Labels in the bundled benchmark are synthetic authored ground truth (not lawyer-reviewed legal opinions). "
        "Weighted risk scores are heuristic indicators, not probabilities. `VERIFIED_FUZZY` matches are excluded from verified legal evidence.",
        "",
        f"## 1. Retrieval Comparison (K={k})",
        "",
        f"| Strategy | Status | Recall@{k} | MRR | nDCG@{k} | Precision@{k} (proxy) | Recall (proxy) | Top-Page Hit | Mean Latency (ms) | Notes |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for mode, data in report["retrieval"]["strategies"].items():
        if data.get("status") != "calculated":
            lines.append(f"| `{mode}` | {data.get('status')} | — | — | — | — | — | — | — | {data.get('reason') or ''} |")
            continue
        s = data["summary"]
        lines.append(
            f"| `{mode}` | calculated | {s[f'recall_at_{k}']} | {s['mrr']} | {s[f'ndcg_at_{k}']} "
            f"| {s[f'context_precision_proxy_at_{k}']} | {s['context_recall_proxy']} "
            f"| {s['page_hit_rate']} | {s['mean_latency_ms']} | {data.get('note') or ''} |"
        )

    lines.extend([
        "",
        "## 2. Genuine RAGAS Metrics",
        "",
        "| Metric | Status | Score | Scored | Failed | Reason |",
        "| :--- | :--- | ---: | ---: | ---: | :--- |",
    ])
    for name, m in report["ragas"]["metrics"].items():
        score = "—" if m["score"] is None else f"{m['score']:.4f}"
        lines.append(
            f"| `{name}` | {m['status']} | {score} | {m.get('samples_scored', 0)} | {m.get('samples_failed', 0)} | {m.get('reason') or ''} |"
        )

    cd = report["clause_detection"]["metrics"]
    lines.extend([
        "",
        f"## 3. Clause Detection (`{report['clause_detection']['detector_mode']}`)",
        "",
        f"- Micro P/R/F1: `{cd['micro_precision']}` / `{cd['micro_recall']}` / `{cd['micro_f1']}`",
        f"- Macro P/R/F1 (supported categories): `{cd['macro_precision']}` / `{cd['macro_recall']}` / `{cd['macro_f1']}`",
        "",
        "| Category | Support | TP | FP | FN | Precision | Recall | F1 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for cat, cm in cd["per_category"].items():
        if cm["support"] > 0 or cm["fp"] > 0:
            lines.append(
                f"| `{cat}` | {cm['support']} | {cm['tp']} | {cm['fp']} | {cm['fn']} | {cm['precision']} | {cm['recall']} | {cm['f1']} |"
            )

    ev = report["evidence_and_citations"]

    def _fmt(v: Any) -> str:
        return "— (skipped)" if v is None else str(v)

    lines.extend([
        "",
        f"## 4. Evidence & Citation Verification (`{ev.get('status', 'calculated')}`)",
        "",
        f"- Cases evaluated: `{ev.get('total_cases', ev['total_findings'])}` | Findings emitted: `{ev['total_findings']}` | Missing: `{ev.get('missing_findings_count', 0)}`",
    ])
    if ev.get("reason"):
        lines.append(f"- Reason: {ev['reason']}")
    lines.extend([
        f"- Exact match rate (`VERIFIED_EXACT`): `{_fmt(ev['exact_evidence_match_rate'])}`",
        f"- Normalized match rate (`VERIFIED_NORMALIZED`): `{_fmt(ev['normalized_evidence_match_rate'])}`",
        f"- Verified legal evidence rate (exact + normalized, **excluding fuzzy**): `{_fmt(ev['verified_evidence_rate'])}`",
        f"- Fuzzy-only rate (`VERIFIED_FUZZY`, unverified): `{_fmt(ev['fuzzy_only_rate'])}`",
        f"- Correct page attribution rate: `{_fmt(ev['correct_page_attribution_rate'])}`",
        f"- Unsupported finding rate: `{_fmt(ev['unsupported_finding_rate'])}`",
        f"- False-positive rate (on `ACCEPTABLE` cases): `{_fmt(ev['false_positive_rate'])}`",
        f"- Unverified finding rate: `{_fmt(ev['unverified_finding_rate'])}`",
    ])

    rk = report["risk_scoring"]
    ra = rk["reviewer_agreement"]
    lines.extend([
        "",
        f"## 5. Risk Severity Scoring (`heuristic_weighted_sum_not_probability`, `{rk.get('status', 'calculated')}`)",
        "",
        f"- Severity accuracy: `{_fmt(rk['severity_accuracy'])}` | Macro F1: `{_fmt(rk['macro_f1'])}`",
    ])
    if rk.get("reason"):
        lines.append(f"- Reason: {rk['reason']}")
    lines.extend([
        f"- Reviewer agreement (Cohen's kappa): `{ra['status']}` ({ra.get('cohens_kappa') if ra.get('cohens_kappa') is not None else ra.get('reason')})",
        "",
        "## 6. Latency & Cost",
        "",
        "| Metric | Value |",
        "| :--- | ---: |",
    ])
    for key, val in report["latency_and_cost"].items():
        lines.append(f"| `{key}` | {'— (skipped/unavailable)' if val is None else val} |")

    if report.get("skipped_components"):
        lines.extend(["", "## 7. Skipped Components & Reasons", ""])
        for item in report["skipped_components"]:
            lines.append(f"- **`{item['component']}`:** {item['reason']}")

    if report.get("per_query_failures"):
        lines.extend(["", "## 8. Per-Query Failures", ""])
        for fail in report["per_query_failures"]:
            lines.append(f"- **`{fail['case_id']}` ({fail['stage']}):** {fail['reason']}")

    return "\n".join(lines) + "\n"


async def run_evaluation(
    *,
    dataset_path: str | Path = DEFAULT_DATASET_PATH,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    top_k: int = 3,
    skip_ragas: bool = False,
    cross_encoder_model: str | None = None,
    baseline_json: str | Path | None = None,
    write_reports: bool = True,
) -> dict[str, Any]:
    """Run full reproducible ContractIQ evaluation and emit JSON/CSV/Markdown reports."""
    benchmark: LoadedBenchmark = load_benchmark_dataset(dataset_path)

    from app.core.config import settings
    from app.services.agents.nodes.extractor import extractor_node
    from app.services.agents.nodes.redline import redline_node
    from app.services.agents.nodes.retriever import retriever_node
    from app.services.agents.nodes.verifier import verifier_node
    from app.services.clause_detection.detector import clause_detector
    from app.services.embedding.embedder import embedding_service
    from app.services.ingestion.chunker import HierarchicalChunker
    from app.services.ingestion.parser import DocumentParser
    from app.services.rag.hybrid_search import hybrid_search_engine
    from app.services.rag.reranker import legal_reranker

    skipped_components: list[dict[str, str]] = []
    per_query_failures: list[dict[str, str]] = []
    timings = {
        "pdf_parsing_ms": 0.0,
        "chunking_ms": 0.0,
        "embedding_generation_ms": 0.0,
        "dense_retrieval_ms": 0.0,
        "bm25_retrieval_ms": 0.0,
        "reranking_ms": 0.0,
        "llm_extraction_ms": 0.0,
        "evidence_verification_ms": 0.0,
        "full_audit_duration_ms": 0.0,
    }
    total_input_tokens = 0
    total_output_tokens = 0
    total_llm_calls = 0

    chunker = HierarchicalChunker()
    contract_chunks_map: dict[str, list[dict[str, Any]]] = {}
    contract_pages_map: dict[str, list[dict[str, Any]]] = {}
    sparse_indices: dict[str, tuple[list[dict[str, Any]], Any]] = {}

    # 1. Render synthetic fixtures to PDFs and parse + chunk through real pipeline components.
    with tempfile.TemporaryDirectory(prefix="contractiq-eval-") as temp_dir:
        for cid, contract in benchmark.contracts.items():
            pdf_path = render_contract_to_pdf(contract, Path(temp_dir) / f"{cid}.pdf")
            t0 = time.perf_counter()
            parsed = DocumentParser.parse_pdf(str(pdf_path), f"eval-{cid}", compute_hash=False)
            timings["pdf_parsing_ms"] += (time.perf_counter() - t0) * 1000.0
            contract_pages_map[cid] = parsed["pages"]

            t1 = time.perf_counter()
            chunks = chunker.chunk_document(cid, parsed["pages"])
            timings["chunking_ms"] += (time.perf_counter() - t1) * 1000.0
            contract_chunks_map[cid] = chunks
            sparse_indices[cid] = hybrid_search_engine.build_sparse_index(chunks)

    # 2. Optional dense embeddings + isolated in-memory Qdrant index.
    dense_ready = False
    dense_skip_reason: str | None = None
    qdrant_client = None
    qmodels = None
    eval_collection = "contractiq_eval_contracts"
    query_vectors: dict[str, list[float]] = {}
    if not embedding_service.dense_enabled:
        dense_skip_reason = "Dense embeddings disabled (EMBEDDING_PROVIDER resolved to bm25)."
    else:
        try:
            all_children: list[tuple[str, dict[str, Any]]] = []
            for cid, chunks in contract_chunks_map.items():
                for chunk in chunks:
                    if not chunk.get("is_parent", False):
                        all_children.append((cid, chunk))
            chunk_texts = [c.get("search_content", c["content"]) for _, c in all_children]
            case_queries = [c["question"] for c in benchmark.cases]
            t_emb = time.perf_counter()
            chunk_vecs = await embedding_service.get_batch_embeddings(chunk_texts, request_id="eval-chunks")
            q_vecs = await embedding_service.get_batch_embeddings(case_queries, request_id="eval-queries")
            timings["embedding_generation_ms"] += (time.perf_counter() - t_emb) * 1000.0

            qdrant_client, qmodels = _prepare_in_memory_qdrant(eval_collection, settings.EMBEDDING_DIMENSIONS)
            points = [
                qmodels.PointStruct(
                    id=str(chunk["id"]),
                    vector=vec,
                    payload={
                        "contract_id": cid,
                        "chunk_id": str(chunk["id"]),
                        "content": chunk["content"],
                        "page_number": chunk["page_number"],
                        "parent_id": chunk.get("parent_id"),
                        "section_title": chunk.get("section_title"),
                        "is_parent": False,
                    },
                )
                for (cid, chunk), vec in zip(all_children, chunk_vecs)
            ]
            qdrant_client.upsert(collection_name=eval_collection, points=points, wait=True)
            for case, vec in zip(benchmark.cases, q_vecs):
                query_vectors[case["case_id"]] = vec
            dense_ready = True
        except Exception as exc:
            dense_skip_reason = _safe_error_summary(exc)
            skipped_components.append({"component": "dense_embeddings_and_qdrant", "reason": dense_skip_reason})

    # 3. Optional cross-encoder reranker.
    cross_encoder, ce_skip_reason = _build_optional_cross_encoder(cross_encoder_model)
    if ce_skip_reason:
        skipped_components.append({"component": "hybrid_cross_encoder", "reason": ce_skip_reason})

    # 4. Retrieval strategy comparison.
    bm25_rows: list[dict[str, Any]] = []
    dense_rows: list[dict[str, Any]] = []
    hybrid_rows: list[dict[str, Any]] = []
    hybrid_lex_rows: list[dict[str, Any]] = []
    hybrid_ce_rows: list[dict[str, Any]] = []
    ragas_input_samples: list[dict[str, Any]] = []

    for case in benchmark.cases:
        cid = case["contract_id"]
        q = case["question"]
        chunks = contract_chunks_map[cid]
        child_chunks, bm25_idx = sparse_indices[cid]
        relevant_ids = identify_relevant_chunk_ids(
            chunks, case["ground_truth_evidence"], int(case["expected_page_number"])
        )

        # BM25-only
        t_bm = time.perf_counter()
        bm25_hits = _bm25_retrieve(q, child_chunks, bm25_idx, limit=15)
        bm_ms = (time.perf_counter() - t_bm) * 1000.0
        timings["bm25_retrieval_ms"] += bm_ms
        bm25_rows.append(_score_retrieval_case(case, relevant_ids, bm25_hits, top_k, bm_ms))

        # Dense + Hybrid
        if dense_ready:
            t_d = time.perf_counter()
            dense_hits = _dense_retrieve(qdrant_client, qmodels, eval_collection, query_vectors[case["case_id"]], cid, limit=15)
            d_ms = (time.perf_counter() - t_d) * 1000.0
            timings["dense_retrieval_ms"] += d_ms
            dense_rows.append(_score_retrieval_case(case, relevant_ids, dense_hits, top_k, d_ms))

            t_h = time.perf_counter()
            fused_hits = hybrid_search_engine.reciprocal_rank_fusion(dense_hits, bm25_hits, k=60)[:15]
            h_ms = (time.perf_counter() - t_h) * 1000.0 + d_ms + bm_ms
            hybrid_rows.append(_score_retrieval_case(case, relevant_ids, fused_hits, top_k, h_ms))
        else:
            fused_hits = bm25_hits

        # Lexical reranker (explicitly marked when operating on BM25-only fallback)
        t_r = time.perf_counter()
        reranked = legal_reranker.rerank(q, fused_hits, top_n=top_k)
        r_ms = (time.perf_counter() - t_r) * 1000.0
        timings["reranking_ms"] += r_ms
        hybrid_lex_rows.append(_score_retrieval_case(case, relevant_ids, reranked, top_k, r_ms))

        if not reranked or int(reranked[0]["page_number"]) != int(case["expected_page_number"]):
            per_query_failures.append({
                "case_id": case["case_id"],
                "stage": "retrieval_lexical_rerank",
                "reason": (
                    "Empty retrieval result"
                    if not reranked
                    else f"Top page {reranked[0]['page_number']} != expected {case['expected_page_number']}"
                ),
            })

        # Optional cross-encoder reranker
        if cross_encoder is not None and fused_hits:
            t_ce = time.perf_counter()
            pairs = [(q, h["content"]) for h in fused_hits]
            ce_scores = cross_encoder.predict(pairs)
            ce_ranked = [
                h for _, h in sorted(zip(ce_scores, fused_hits), key=lambda pair: float(pair[0]), reverse=True)
            ][:top_k]
            ce_ms = (time.perf_counter() - t_ce) * 1000.0
            hybrid_ce_rows.append(_score_retrieval_case(case, relevant_ids, ce_ranked, top_k, ce_ms))

        ragas_input_samples.append({
            "case_id": case["case_id"],
            "user_input": q,
            "retrieved_contexts": [h["content"] for h in reranked],
            "reference": case["expected_answer"],
            "response": "",  # populated from real audit extraction below when available
        })

    retrieval_strategies: dict[str, Any] = {
        "bm25_only": {"status": "calculated", "summary": summarize_retrieval_rows(bm25_rows, top_k), "cases": bm25_rows},
        "dense_only": (
            {"status": "calculated", "summary": summarize_retrieval_rows(dense_rows, top_k), "cases": dense_rows}
            if dense_ready
            else {"status": "skipped", "reason": dense_skip_reason}
        ),
        "hybrid_bm25_dense": (
            {"status": "calculated", "summary": summarize_retrieval_rows(hybrid_rows, top_k), "cases": hybrid_rows}
            if dense_ready
            else {"status": "skipped", "reason": dense_skip_reason}
        ),
        "hybrid_lexical_reranker": {
            "status": "calculated",
            "note": "" if dense_ready else "BM25-only fallback candidates (dense unavailable)",
            "summary": summarize_retrieval_rows(hybrid_lex_rows, top_k),
            "cases": hybrid_lex_rows,
        },
        "hybrid_cross_encoder": (
            {"status": "calculated", "summary": summarize_retrieval_rows(hybrid_ce_rows, top_k), "cases": hybrid_ce_rows}
            if cross_encoder is not None
            else {"status": "skipped", "reason": ce_skip_reason}
        ),
    }

    # 5. Clause detection evaluation (uses real detector — CUAD_ML or HEURISTIC honestly reported).
    cd_diag = clause_detector.get_diagnostics()
    y_true_clauses: list[set[str]] = []
    y_pred_clauses: list[set[str]] = []
    eval_labels = sorted({
        str(c["cuad_category_id"]) for c in benchmark.cases if c.get("cuad_category_id")
    })
    for cid, chunks in contract_chunks_map.items():
        children = [c for c in chunks if not c.get("is_parent", False)]
        detected = clause_detector.detect_clauses_in_chunks(children)
        pred_cats = {str(d["category_id"]) for d in detected if d.get("category_id") in eval_labels}
        true_cats = {
            str(c["cuad_category_id"]) for c in benchmark.cases
            if c["contract_id"] == cid and c.get("cuad_category_id")
        }
        y_true_clauses.append(true_cats)
        y_pred_clauses.append(pred_cats)
    clause_metrics = compute_multilabel_metrics(y_true_clauses, y_pred_clauses, labels=eval_labels)

    # 6. Audit extraction + verification + risk scoring using real LangGraph nodes.
    evidence_records: list[dict[str, Any]] = []
    risk_true: list[str] = []
    risk_pred: list[str] = []
    risk_secondary: list[str | None] = []
    extracted_response_by_case: dict[str, str] = {}

    for cid, contract in benchmark.contracts.items():
        cases_for_contract = [c for c in benchmark.cases if c["contract_id"] == cid]
        if not cases_for_contract:
            continue
        chunks = contract_chunks_map[cid]
        parent_map = {c["id"]: c["content"] for c in chunks if c["is_parent"]}
        full_text = " ".join(c["content"] for c in chunks if not c["is_parent"])
        state: dict[str, Any] = {
            "contract_id": cid,
            "contract_text": full_text,
            "contract_type": "COMMERCIAL_AGREEMENT",
            "total_pages": len(contract_pages_map[cid]),
            "playbook_name": f"Eval Playbook ({cid})",
            "playbook_rules": [c["playbook_rule"] for c in cases_for_contract],
            "all_chunks": chunks,
            "parent_chunks_map": parent_map,
            "retrieved_contexts": {},
            "legal_contexts": {},
            "extracted_findings": [],
            "verified_findings": [],
            "overall_risk_score": 0.0,
            "potential_risk_score": 0.0,
            "potential_risk_count": 0,
            "review_complete": False,
            "risk_level": "LOW",
            "executive_summary": "",
            "query_mode": "CONTRACT_ONLY",
            "request_id": f"eval-audit-{cid}",
            "audit_id": f"eval-audit-{cid}",
            "error": None,
        }

        audit_t0 = time.perf_counter()
        ret_out = await retriever_node(state)
        state.update(ret_out)

        ext_t0 = time.perf_counter()
        ext_out = await extractor_node(state)
        timings["llm_extraction_ms"] += (time.perf_counter() - ext_t0) * 1000.0
        state.update(ext_out)

        cov = state.get("audit_coverage", {})
        total_input_tokens += int(cov.get("input_tokens") or 0)
        total_output_tokens += int(cov.get("output_tokens") or 0)
        total_llm_calls += int(cov.get("llm_calls") or 0)

        ver_t0 = time.perf_counter()
        ver_out = await verifier_node(state)
        timings["evidence_verification_ms"] += (time.perf_counter() - ver_t0) * 1000.0
        state.update(ver_out)

        red_out = await redline_node(state)
        state.update(red_out)
        timings["full_audit_duration_ms"] += (time.perf_counter() - audit_t0) * 1000.0

        verified_findings = state.get("verified_findings", [])
        for case in cases_for_contract:
            finding = _match_finding_to_case(verified_findings, case)
            if finding is None:
                evidence_records.append({
                    "case_id": case["case_id"],
                    "verification_status": "MISSING_FINDING",
                    "is_verified": False,
                    "document_match_found": False,
                    "predicted_page": None,
                    "expected_page": int(case["expected_page_number"]),
                    "expected_severity": case["expected_severity"],
                    "predicted_severity": None,
                })
                per_query_failures.append({
                    "case_id": case["case_id"],
                    "stage": "audit_extraction",
                    "reason": "No finding emitted for rule (LLM provider unavailable, failed, or no trigger match).",
                })
            else:
                pred_sev = str(finding.get("severity", "LOW")).upper()
                risk_true.append(str(case["expected_severity"]).upper())
                risk_pred.append(pred_sev)
                risk_secondary.append(case.get("secondary_reviewer_severity"))
                evidence_records.append({
                    "case_id": case["case_id"],
                    "verification_status": finding.get("verification_status", "UNVERIFIED"),
                    "is_verified": bool(finding.get("is_verified", False)),
                    "document_match_found": bool(finding.get("document_match_found", False)),
                    "predicted_page": finding.get("page_number"),
                    "expected_page": int(case["expected_page_number"]),
                    "expected_severity": case["expected_severity"],
                    "predicted_severity": pred_sev,
                })
                extracted_response_by_case[case["case_id"]] = (
                    f"{finding.get('deviation_explanation', '')} Quote: {finding.get('original_text', '')}"
                ).strip()
                if not finding.get("is_verified"):
                    per_query_failures.append({
                        "case_id": case["case_id"],
                        "stage": "evidence_verification",
                        "reason": f"Finding unverified ({finding.get('verification_status')} / {finding.get('verification_method')}).",
                    })

    # Populate RAGAS response strings ONLY from real generated outputs (no ground-truth leakage).
    ragas_eligible = [
        {**s, "response": extracted_response_by_case.get(s["case_id"], "")}
        for s in ragas_input_samples
    ]
    if not skip_ragas and not any(s["response"] for s in ragas_eligible):
        # Context-only RAGAS metrics still require an LLM judge; Faithfulness & AnswerRelevancy
        # cannot be scored without generated responses.
        ragas_result = await _run_ragas_metrics(
            [
                {**s, "response": s["response"] or "No generated response was produced."}
                for s in ragas_eligible
            ],
            skip_ragas=False,
        )
        for mname in ("faithfulness", "answer_relevancy"):
            if ragas_result["metrics"][mname]["status"] != "skipped":
                ragas_result["metrics"][mname] = {
                    "status": "skipped",
                    "score": None,
                    "samples_scored": 0,
                    "samples_failed": 0,
                    "reason": "No LLM-generated audit responses were produced (provider unavailable or failed).",
                }
    else:
        ragas_result = await _run_ragas_metrics(ragas_eligible, skip_ragas=skip_ragas)

    evidence_metrics = compute_evidence_metrics(evidence_records)
    if risk_true:
        risk_metrics = compute_risk_severity_metrics(risk_true, risk_pred, risk_secondary)
        risk_metrics["status"] = "calculated" if evidence_metrics.get("missing_findings_count", 0) == 0 else "partial"
    else:
        risk_metrics = {
            "status": "skipped",
            "reason": "No audit findings emitted for severity evaluation (provider unavailable or retrieval failed).",
            "score_type": "heuristic_weighted_sum_not_probability",
            "cases": 0,
            "severity_accuracy": None,
            "macro_f1": None,
            "labels": list(SEVERITY_LABELS),
            "confusion_matrix": [[0 for _ in SEVERITY_LABELS] for _ in SEVERITY_LABELS],
            "reviewer_agreement": {
                "status": "skipped",
                "reason": "No secondary human reviewer labels present in dataset.",
                "cohens_kappa": None,
            },
        }

    provider_name, model_name, _ = _select_ragas_llm_client()
    est_cost = (
        estimate_cost_usd(model_name, total_input_tokens, total_output_tokens)
        if total_llm_calls > 0 else None
    )

    latency_and_cost = {
        **{k: round(v, 3) for k, v in timings.items()},
        "llm_calls": total_llm_calls,
        "input_tokens": total_input_tokens,
        "output_tokens": total_output_tokens,
        "estimated_cost_usd": est_cost,
        "cost_model": model_name,
    }
    if total_llm_calls > 0 and est_cost is None:
        skipped_components.append({
            "component": "estimated_cost_usd",
            "reason": f"No published unit pricing configured for model '{model_name}'.",
        })

    baseline_comparison = None
    if baseline_json:
        b_path = Path(baseline_json)
        if b_path.is_file():
            baseline = json.loads(b_path.read_text(encoding="utf-8"))
            baseline_comparison = {
                "baseline_path": str(b_path),
                "baseline_timestamp_utc": baseline.get("metadata", {}).get("timestamp_utc"),
                "full_audit_duration_ms_delta": round(
                    latency_and_cost["full_audit_duration_ms"]
                    - float(baseline.get("latency_and_cost", {}).get("full_audit_duration_ms", 0.0)),
                    3,
                ),
            }

    report: dict[str, Any] = {
        "metadata": {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "dataset_version": benchmark.dataset_version,
            "dataset_path": benchmark.dataset_path,
            "fixtures_path": benchmark.fixtures_path,
            "label_source": benchmark.label_source,
            "lawyer_reviewed": benchmark.lawyer_reviewed,
            "human_reviewer_notes": benchmark.human_reviewer_notes,
            "case_count": len(benchmark.cases),
            "contract_count": len(benchmark.contracts),
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "provider_versions": {
                "ragas": _package_version("ragas"),
                "openai": _package_version("openai"),
                "groq": _package_version("groq"),
                "qdrant-client": _package_version("qdrant-client"),
                "rank-bm25": _package_version("rank-bm25"),
                "scikit-learn": _package_version("scikit-learn"),
                "langgraph": _package_version("langgraph"),
            },
            "active_llm_provider": provider_name,
            "active_llm_model": model_name,
            "embedding_provider_setting": settings.EMBEDDING_PROVIDER,
            "embedding_model": settings.DEFAULT_EMBEDDING_MODEL,
        },
        "retrieval": {
            "top_k": top_k,
            "strategies": retrieval_strategies,
        },
        "ragas": ragas_result,
        "clause_detection": {
            "detector_mode": cd_diag["mode"],
            "classifier_class": cd_diag["classifier_class"],
            "model_dir": cd_diag["model_dir"],
            "categories_evaluated": eval_labels,
            "metrics": clause_metrics,
        },
        "evidence_and_citations": evidence_metrics,
        "risk_scoring": risk_metrics,
        "latency_and_cost": latency_and_cost,
        "baseline_comparison": baseline_comparison,
        "skipped_components": skipped_components,
        "per_query_failures": per_query_failures,
    }

    if write_reports:
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "eval_results.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        _write_csv_summary(report, out / "eval_summary.csv")
        (out / "eval_report.md").write_text(_render_markdown_report(report), encoding="utf-8")

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=str, default=str(DEFAULT_DATASET_PATH))
    parser.add_argument("--output-dir", type=str, default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument("--top-k", type=int, default=3)
    parser.add_argument("--skip-ragas", action="store_true")
    parser.add_argument("--cross-encoder-model", type=str, default=None)
    parser.add_argument("--baseline-json", type=str, default=None)
    args = parser.parse_args()

    try:
        report = asyncio.run(run_evaluation(
            dataset_path=args.dataset,
            output_dir=args.output_dir,
            top_k=max(1, args.top_k),
            skip_ragas=args.skip_ragas,
            cross_encoder_model=args.cross_encoder_model,
            baseline_json=args.baseline_json,
        ))
    except DatasetValidationError as exc:
        print(f"Dataset validation failed: {exc}", file=sys.stderr)
        return 2

    print(json.dumps({
        "dataset_version": report["metadata"]["dataset_version"],
        "output_dir": args.output_dir,
        "retrieval_bm25_only": report["retrieval"]["strategies"]["bm25_only"]["summary"],
        "ragas_metrics": {k: {"status": v["status"], "score": v["score"]} for k, v in report["ragas"]["metrics"].items()},
        "clause_detection_mode": report["clause_detection"]["detector_mode"],
        "clause_detection_micro_f1": report["clause_detection"]["metrics"]["micro_f1"],
        "evidence_verified_rate": report["evidence_and_citations"]["verified_evidence_rate"],
        "risk_severity_accuracy": report["risk_scoring"]["severity_accuracy"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
