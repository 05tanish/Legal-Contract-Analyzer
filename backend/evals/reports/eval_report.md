# ContractIQ Evaluation Report

- **Timestamp (UTC):** `2026-12-30T10:39:44.333936+00:00`
- **Dataset Version:** `1.0.0` (`lawyer_reviewed=False`, source: `synthetic_authored_ground_truth`)
- **RAGAS Version:** `0.4.4`
- **Judge LLM:** `None` / `None`
- **Clause Detector Mode:** `CUAD_ML` (`OneVsRestClassifier`)
- **Python / Platform:** `3.12.5` / `macOS-15.8.5-arm64-arm-64bit`

> Labels in the bundled benchmark are synthetic authored ground truth (not lawyer-reviewed legal opinions). Weighted risk scores are heuristic indicators, not probabilities. `VERIFIED_FUZZY` matches are excluded from verified legal evidence.

## 1. Retrieval Comparison (K=3)

| Strategy | Status | Recall@3 | MRR | nDCG@3 | Precision@3 (proxy) | Recall (proxy) | Top-Page Hit | Mean Latency (ms) | Notes |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `bm25_only` | calculated | 1.0 | 0.85 | 0.8893 | 0.85 | 1.0 | 1.0 | 0.467 |  |
| `dense_only` | skipped | — | — | — | — | — | — | — | Dense embeddings disabled (EMBEDDING_PROVIDER resolved to bm25). |
| `hybrid_bm25_dense` | skipped | — | — | — | — | — | — | — | Dense embeddings disabled (EMBEDDING_PROVIDER resolved to bm25). |
| `hybrid_lexical_reranker` | calculated | 1.0 | 0.85 | 0.8893 | 0.85 | 1.0 | 1.0 | 0.396 | BM25-only fallback candidates (dense unavailable) |
| `hybrid_cross_encoder` | skipped | — | — | — | — | — | — | — | Cross-encoder comparison disabled (pass --cross-encoder-model to enable). |

## 2. Genuine RAGAS Metrics

| Metric | Status | Score | Scored | Failed | Reason |
| :--- | :--- | ---: | ---: | ---: | :--- |
| `faithfulness` | skipped | — | 0 | 0 | Skipped via --skip-ragas flag. |
| `answer_relevancy` | skipped | — | 0 | 0 | Skipped via --skip-ragas flag. |
| `context_precision_with_reference` | skipped | — | 0 | 0 | Skipped via --skip-ragas flag. |
| `context_recall` | skipped | — | 0 | 0 | Skipped via --skip-ragas flag. |

## 3. Clause Detection (`CUAD_ML`)

- Micro P/R/F1: `0.8889` / `0.8` / `0.8421`
- Macro P/R/F1 (supported categories): `0.7222` / `0.7778` / `0.7407`

| Category | Support | TP | FP | FN | Precision | Recall | F1 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `cap_on_liability` | 1 | 1 | 1 | 0 | 0.5 | 1.0 | 0.6667 |
| `confidentiality` | 1 | 1 | 0 | 0 | 1.0 | 1.0 | 1.0 |
| `dispute_resolution` | 1 | 1 | 0 | 0 | 1.0 | 1.0 | 1.0 |
| `governing_law` | 2 | 2 | 0 | 0 | 1.0 | 1.0 | 1.0 |
| `indemnity` | 1 | 1 | 0 | 0 | 1.0 | 1.0 | 1.0 |
| `no_solicit_of_employees` | 1 | 0 | 0 | 1 | 0.0 | 0.0 | 0.0 |
| `non_compete` | 1 | 1 | 0 | 0 | 1.0 | 1.0 | 1.0 |
| `termination_for_convenience` | 1 | 0 | 0 | 1 | 0.0 | 0.0 | 0.0 |
| `uncapped_liability` | 1 | 1 | 0 | 0 | 1.0 | 1.0 | 1.0 |

## 4. Evidence & Citation Verification (`partial`)

- Cases evaluated: `10` | Findings emitted: `5` | Missing: `5`
- Exact match rate (`VERIFIED_EXACT`): `1.0`
- Normalized match rate (`VERIFIED_NORMALIZED`): `0.0`
- Verified legal evidence rate (exact + normalized, **excluding fuzzy**): `0.0`
- Fuzzy-only rate (`VERIFIED_FUZZY`, unverified): `0.0`
- Correct page attribution rate: `1.0`
- Unsupported finding rate: `0.0`
- False-positive rate (on `ACCEPTABLE` cases): `— (skipped)`
- Unverified finding rate: `1.0`

## 5. Risk Severity Scoring (`heuristic_weighted_sum_not_probability`, `partial`)

- Severity accuracy: `1.0` | Macro F1: `1.0`
- Reviewer agreement (Cohen's kappa): `skipped` (No secondary human reviewer labels present in dataset.)

## 6. Latency & Cost

| Metric | Value |
| :--- | ---: |
| `pdf_parsing_ms` | 20.037 |
| `chunking_ms` | 0.479 |
| `embedding_generation_ms` | 0.0 |
| `dense_retrieval_ms` | 0.0 |
| `bm25_retrieval_ms` | 4.669 |
| `reranking_ms` | 3.962 |
| `llm_extraction_ms` | 0.155 |
| `evidence_verification_ms` | 0.924 |
| `full_audit_duration_ms` | 11.994 |
| `llm_calls` | 0 |
| `input_tokens` | 0 |
| `output_tokens` | 0 |
| `estimated_cost_usd` | — (skipped/unavailable) |
| `cost_model` | — (skipped/unavailable) |

## 7. Skipped Components & Reasons

- **`hybrid_cross_encoder`:** Cross-encoder comparison disabled (pass --cross-encoder-model to enable).

## 8. Per-Query Failures

- **`in_governing_law_01` (evidence_verification):** Finding unverified (VERIFIED_EXACT / exact_page_substring).
- **`in_confidentiality_01` (audit_extraction):** No finding emitted for rule (LLM provider unavailable, failed, or no trigger match).
- **`in_liability_cap_01` (audit_extraction):** No finding emitted for rule (LLM provider unavailable, failed, or no trigger match).
- **`in_indemnity_01` (evidence_verification):** Finding unverified (VERIFIED_EXACT / exact_page_substring).
- **`in_termination_01` (evidence_verification):** Finding unverified (VERIFIED_EXACT / exact_page_substring).
- **`in_non_compete_01` (evidence_verification):** Finding unverified (VERIFIED_EXACT / exact_page_substring).
- **`in_dispute_resolution_01` (audit_extraction):** No finding emitted for rule (LLM provider unavailable, failed, or no trigger match).
- **`de_uncapped_liability_01` (evidence_verification):** Finding unverified (VERIFIED_EXACT / exact_page_substring).
- **`de_non_solicitation_01` (audit_extraction):** No finding emitted for rule (LLM provider unavailable, failed, or no trigger match).
- **`de_governing_law_01` (audit_extraction):** No finding emitted for rule (LLM provider unavailable, failed, or no trigger match).
