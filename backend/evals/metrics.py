from __future__ import annotations

import math
import re
import statistics
import unicodedata
from typing import Any

SEVERITY_LABELS = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "ACCEPTABLE")

# Published OpenAI reference pricing (USD per 1M tokens); unknown models return None.
MODEL_PRICING_USD_PER_1M: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "text-embedding-3-large": (0.13, 0.0),
    "text-embedding-3-small": (0.02, 0.0),
}


def normalize_text(text: str) -> str:
    value = unicodedata.normalize("NFKC", text or "").replace("\u00ad", "")
    value = re.sub(r"(?<=\w)-\s*\n\s*(?=\w)", "", value)
    value = value.translate(str.maketrans({
        "“": '"', "”": '"', "„": '"', "’": "'", "‘": "'", "–": "-", "—": "-",
    }))
    return re.sub(r"\s+", " ", value).strip().casefold()


def estimate_cost_usd(
    model_name: str | None,
    input_tokens: int,
    output_tokens: int = 0,
) -> float | None:
    if not model_name:
        return None
    pricing = MODEL_PRICING_USD_PER_1M.get(model_name)
    if pricing is None:
        return None
    in_rate, out_rate = pricing
    return round((max(0, input_tokens) * in_rate + max(0, output_tokens) * out_rate) / 1_000_000.0, 8)


def identify_relevant_chunk_ids(
    chunks: list[dict[str, Any]],
    ground_truth_evidence: str,
    expected_page_number: int,
) -> set[str]:
    """Identify child chunks carrying the ground-truth evidence (exact normalized or high token overlap)."""
    child_chunks = [c for c in chunks if not c.get("is_parent", False)]
    gt_norm = normalize_text(ground_truth_evidence)
    if not gt_norm:
        return set()
    gt_tokens = set(re.findall(r"\w+", gt_norm))
    exact_hits: set[str] = set()
    overlap_hits: set[str] = set()
    for chunk in child_chunks:
        cid = str(chunk.get("id") or chunk.get("chunk_id") or "")
        if not cid:
            continue
        c_norm = normalize_text(str(chunk.get("content", "")))
        if not c_norm:
            continue
        same_page = int(chunk.get("page_number") or 0) == int(expected_page_number)
        if gt_norm in c_norm or c_norm in gt_norm:
            exact_hits.add(cid)
        elif same_page and gt_tokens:
            c_tokens = set(re.findall(r"\w+", c_norm))
            # Chunk must cover a substantive part of the evidence on the expected page.
            if len(gt_tokens & c_tokens) / max(1, len(c_tokens)) >= 0.45 and len(gt_tokens & c_tokens) >= 8:
                overlap_hits.add(cid)
    return exact_hits or overlap_hits


def recall_at_k(relevant_ids: set[str], retrieved_ids: list[str], k: int) -> float:
    if not relevant_ids or k <= 0:
        return 0.0
    top = set(retrieved_ids[:k])
    return len(relevant_ids & top) / len(relevant_ids)


def mrr_score(relevant_ids: set[str], retrieved_ids: list[str]) -> float:
    if not relevant_ids:
        return 0.0
    for rank, cid in enumerate(retrieved_ids, start=1):
        if cid in relevant_ids:
            return 1.0 / rank
    return 0.0


def ndcg_at_k(relevant_ids: set[str], retrieved_ids: list[str], k: int) -> float:
    if not relevant_ids or k <= 0:
        return 0.0
    dcg = 0.0
    for rank, cid in enumerate(retrieved_ids[:k], start=1):
        if cid in relevant_ids:
            dcg += 1.0 / math.log2(rank + 1)
    ideal_hits = min(len(relevant_ids), k)
    idcg = sum(1.0 / math.log2(rank + 1) for rank in range(1, ideal_hits + 1))
    return dcg / idcg if idcg > 0 else 0.0


def deterministic_context_precision_at_k(
    relevant_ids: set[str],
    retrieved_ids: list[str],
    k: int,
) -> float:
    """Rank-weighted binary relevance precision@K (non-LLM proxy for retrieval ranking)."""
    if not retrieved_ids or k <= 0:
        return 0.0
    top = retrieved_ids[:k]
    hits = 0
    precisions: list[float] = []
    for rank, cid in enumerate(top, start=1):
        if cid in relevant_ids:
            hits += 1
            precisions.append(hits / rank)
    return sum(precisions) / hits if hits else 0.0


def deterministic_context_recall_from_text(
    retrieved_texts: list[str],
    ground_truth_evidence: str,
) -> float:
    """Token-coverage recall of ground-truth evidence inside retrieved text (non-LLM proxy)."""
    gt_tokens = set(re.findall(r"\w+", normalize_text(ground_truth_evidence)))
    if not gt_tokens or not retrieved_texts:
        return 0.0
    ctx_tokens = set(re.findall(r"\w+", normalize_text(" ".join(retrieved_texts))))
    return len(gt_tokens & ctx_tokens) / len(gt_tokens)


def summarize_retrieval_rows(rows: list[dict[str, Any]], k: int) -> dict[str, Any]:
    if not rows:
        return {
            "cases": 0,
            f"recall_at_{k}": 0.0,
            "mrr": 0.0,
            f"ndcg_at_{k}": 0.0,
            f"context_precision_proxy_at_{k}": 0.0,
            "context_recall_proxy": 0.0,
            "page_hit_rate": 0.0,
            "mean_latency_ms": 0.0,
        }
    return {
        "cases": len(rows),
        f"recall_at_{k}": round(statistics.mean(r["recall_at_k"] for r in rows), 4),
        "mrr": round(statistics.mean(r["mrr"] for r in rows), 4),
        f"ndcg_at_{k}": round(statistics.mean(r["ndcg_at_k"] for r in rows), 4),
        f"context_precision_proxy_at_{k}": round(statistics.mean(r["context_precision_proxy"] for r in rows), 4),
        "context_recall_proxy": round(statistics.mean(r["context_recall_proxy"] for r in rows), 4),
        "page_hit_rate": round(statistics.mean(1.0 if r["top_page_matches"] else 0.0 for r in rows), 4),
        "mean_latency_ms": round(statistics.mean(r["latency_ms"] for r in rows), 3),
    }


def compute_multilabel_metrics(
    y_true_sets: list[set[str]],
    y_pred_sets: list[set[str]],
    labels: list[str] | None = None,
) -> dict[str, Any]:
    if len(y_true_sets) != len(y_pred_sets):
        raise ValueError("y_true_sets and y_pred_sets must have equal length")
    label_list = sorted(set(labels) if labels is not None else set().union(*y_true_sets, *y_pred_sets))
    per_category: dict[str, dict[str, Any]] = {}
    confusion_matrices: dict[str, list[list[int]]] = {}
    total_tp = total_fp = total_fn = 0

    for label in label_list:
        tp = fp = fn = tn = 0
        for truth, pred in zip(y_true_sets, y_pred_sets):
            in_t = label in truth
            in_p = label in pred
            if in_t and in_p:
                tp += 1
            elif not in_t and in_p:
                fp += 1
            elif in_t and not in_p:
                fn += 1
            else:
                tn += 1
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        per_category[label] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "support": tp + fn,
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
        }
        confusion_matrices[label] = [[tn, fp], [fn, tp]]
        total_tp += tp
        total_fp += fp
        total_fn += fn

    micro_p = total_tp / (total_tp + total_fp) if (total_tp + total_fp) else 0.0
    micro_r = total_tp / (total_tp + total_fn) if (total_tp + total_fn) else 0.0
    micro_f1 = (2 * micro_p * micro_r / (micro_p + micro_r)) if (micro_p + micro_r) else 0.0

    supported = [m for m in per_category.values() if m["support"] > 0]
    macro_p = statistics.mean(m["precision"] for m in supported) if supported else 0.0
    macro_r = statistics.mean(m["recall"] for m in supported) if supported else 0.0
    macro_f1 = statistics.mean(m["f1"] for m in supported) if supported else 0.0

    return {
        "micro_precision": round(micro_p, 4),
        "micro_recall": round(micro_r, 4),
        "micro_f1": round(micro_f1, 4),
        "macro_precision": round(macro_p, 4),
        "macro_recall": round(macro_r, 4),
        "macro_f1": round(macro_f1, 4),
        "per_category": per_category,
        "confusion_matrices_ovr": confusion_matrices,
    }


def compute_evidence_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {
            "status": "skipped",
            "reason": "No audit findings were emitted for evaluation.",
            "total_cases": 0,
            "total_findings": 0,
            "missing_findings_count": 0,
            "exact_evidence_match_rate": None,
            "normalized_evidence_match_rate": None,
            "verified_evidence_rate": None,
            "fuzzy_only_rate": None,
            "correct_page_attribution_rate": None,
            "unsupported_finding_rate": None,
            "false_positive_rate": None,
            "unverified_finding_rate": None,
        }
    total_cases = len(records)
    emitted = [r for r in records if r.get("verification_status") != "MISSING_FINDING"]
    missing_count = total_cases - len(emitted)
    if not emitted:
        return {
            "status": "skipped",
            "reason": f"No audit findings emitted across {total_cases} case(s) (provider unavailable or retrieval failed).",
            "total_cases": total_cases,
            "total_findings": 0,
            "missing_findings_count": missing_count,
            "exact_evidence_match_rate": None,
            "normalized_evidence_match_rate": None,
            "verified_evidence_rate": None,
            "fuzzy_only_rate": None,
            "correct_page_attribution_rate": None,
            "unsupported_finding_rate": None,
            "false_positive_rate": None,
            "unverified_finding_rate": None,
            "note": "VERIFIED_FUZZY matches are excluded from verified_evidence_rate and counted in unverified_finding_rate.",
        }
    n = len(emitted)
    exact = sum(r.get("verification_status") == "VERIFIED_EXACT" for r in emitted)
    norm = sum(r.get("verification_status") == "VERIFIED_NORMALIZED" for r in emitted)
    fuzzy = sum(r.get("verification_status") == "VERIFIED_FUZZY" for r in emitted)
    # Fuzzy matches MUST NEVER be counted as verified legal evidence.
    verified = sum(
        bool(r.get("is_verified")) and r.get("verification_status") in ("VERIFIED_EXACT", "VERIFIED_NORMALIZED")
        for r in emitted
    )
    page_ok = sum(
        r.get("predicted_page") is not None and int(r.get("predicted_page")) == int(r.get("expected_page"))
        for r in emitted
    )
    unsupported = sum(
        r.get("verification_status") not in ("VERIFIED_EXACT", "VERIFIED_NORMALIZED")
        and not bool(r.get("document_match_found"))
        for r in emitted
    )
    unverified = n - verified
    acceptable_cases = [r for r in emitted if str(r.get("expected_severity", "")).upper() == "ACCEPTABLE"]
    false_pos = sum(str(r.get("predicted_severity", "LOW")).upper() != "ACCEPTABLE" for r in acceptable_cases)
    fp_rate = round(false_pos / len(acceptable_cases), 4) if acceptable_cases else None

    return {
        "status": "calculated" if missing_count == 0 else "partial",
        "total_cases": total_cases,
        "total_findings": n,
        "missing_findings_count": missing_count,
        "exact_evidence_match_rate": round(exact / n, 4),
        "normalized_evidence_match_rate": round(norm / n, 4),
        "verified_evidence_rate": round(verified / n, 4),
        "fuzzy_only_rate": round(fuzzy / n, 4),
        "correct_page_attribution_rate": round(page_ok / n, 4),
        "unsupported_finding_rate": round(unsupported / n, 4),
        "false_positive_rate": fp_rate,
        "unverified_finding_rate": round(unverified / n, 4),
        "acceptable_case_count": len(acceptable_cases),
        "note": "VERIFIED_FUZZY matches are excluded from verified_evidence_rate and counted in unverified_finding_rate.",
    }


def cohens_kappa(labels_a: list[str], labels_b: list[str], classes: tuple[str, ...] = SEVERITY_LABELS) -> float | None:
    if not labels_a or len(labels_a) != len(labels_b):
        return None
    n = len(labels_a)
    po = sum(a == b for a, b in zip(labels_a, labels_b)) / n
    pe = sum(
        (sum(a == c for a in labels_a) / n) * (sum(b == c for b in labels_b) / n)
        for c in classes
    )
    if math.isclose(1.0 - pe, 0.0):
        return 1.0 if math.isclose(po, 1.0) else 0.0
    return round((po - pe) / (1.0 - pe), 4)


def compute_risk_severity_metrics(
    y_true: list[str],
    y_pred: list[str],
    secondary_reviewer_labels: list[str | None] | None = None,
) -> dict[str, Any]:
    if len(y_true) != len(y_pred):
        raise ValueError("y_true and y_pred must have equal length")
    norm_true = [str(v).upper() for v in y_true]
    norm_pred = [str(v).upper() for v in y_pred]
    labels = list(SEVERITY_LABELS)
    idx_map = {label: idx for idx, label in enumerate(labels)}
    matrix = [[0 for _ in labels] for _ in labels]
    for t, p in zip(norm_true, norm_pred):
        if t in idx_map and p in idx_map:
            matrix[idx_map[t]][idx_map[p]] += 1

    acc = (sum(t == p for t, p in zip(norm_true, norm_pred)) / len(norm_true)) if norm_true else 0.0
    f1s: list[float] = []
    for label in labels:
        if label not in norm_true:
            continue
        tp = sum(t == label and p == label for t, p in zip(norm_true, norm_pred))
        fp = sum(t != label and p == label for t, p in zip(norm_true, norm_pred))
        fn = sum(t == label and p != label for t, p in zip(norm_true, norm_pred))
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1s.append((2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0)
    macro_f1 = statistics.mean(f1s) if f1s else 0.0

    reviewer_agreement: dict[str, Any]
    if secondary_reviewer_labels:
        paired = [
            (t, str(r).upper())
            for t, r in zip(norm_true, secondary_reviewer_labels)
            if r is not None and str(r).strip()
        ]
        if paired:
            a, b = zip(*paired)
            reviewer_agreement = {
                "status": "calculated",
                "paired_cases": len(paired),
                "cohens_kappa": cohens_kappa(list(a), list(b)),
            }
        else:
            reviewer_agreement = {
                "status": "skipped",
                "reason": "No secondary human reviewer labels present in dataset.",
                "cohens_kappa": None,
            }
    else:
        reviewer_agreement = {
            "status": "skipped",
            "reason": "No secondary human reviewer labels present in dataset.",
            "cohens_kappa": None,
        }

    return {
        "score_type": "heuristic_weighted_sum_not_probability",
        "cases": len(norm_true),
        "severity_accuracy": round(acc, 4),
        "macro_f1": round(macro_f1, 4),
        "labels": labels,
        "confusion_matrix": matrix,
        "reviewer_agreement": reviewer_agreement,
    }
