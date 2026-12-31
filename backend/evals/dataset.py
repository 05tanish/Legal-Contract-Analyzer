from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REQUIRED_DATASET_FIELDS = ("dataset_version", "fixtures_file", "cases")
REQUIRED_CASE_FIELDS = (
    "case_id",
    "contract_id",
    "question",
    "expected_answer",
    "expected_clause_category",
    "ground_truth_evidence",
    "expected_page_number",
    "playbook_rule",
    "expected_severity",
    "jurisdiction",
)
VALID_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "ACCEPTABLE")
DEFAULT_DATASET_PATH = Path(__file__).resolve().parent / "benchmark_dataset.json"


class DatasetValidationError(ValueError):
    """Raised when evaluation benchmark data is missing required ground-truth fields."""


@dataclass(frozen=True)
class LoadedBenchmark:
    dataset_version: str
    description: str
    label_source: str
    lawyer_reviewed: bool
    human_reviewer_notes: str
    dataset_path: str
    fixtures_path: str
    contracts: dict[str, dict[str, Any]]
    cases: list[dict[str, Any]]


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_benchmark_payload(
    dataset: dict[str, Any],
    contracts: dict[str, dict[str, Any]],
) -> None:
    if not isinstance(dataset, dict):
        raise DatasetValidationError("Benchmark dataset must be a JSON object.")
    for field in REQUIRED_DATASET_FIELDS:
        if field not in dataset or not dataset[field]:
            raise DatasetValidationError(f"Benchmark dataset missing required field: {field}")

    cases = dataset["cases"]
    if not isinstance(cases, list) or not cases:
        raise DatasetValidationError("Benchmark dataset 'cases' must be a non-empty list.")

    seen_ids: set[str] = set()
    for idx, case in enumerate(cases):
        if not isinstance(case, dict):
            raise DatasetValidationError(f"Case at index {idx} must be an object.")
        for field in REQUIRED_CASE_FIELDS:
            if field not in case:
                raise DatasetValidationError(
                    f"Case index {idx} ({case.get('case_id', 'unknown')}) missing required field: {field}"
                )
        case_id = case["case_id"]
        if not _is_non_empty_str(case_id):
            raise DatasetValidationError(f"Case index {idx} has empty case_id.")
        if case_id in seen_ids:
            raise DatasetValidationError(f"Duplicate case_id in benchmark dataset: {case_id}")
        seen_ids.add(case_id)

        for str_field in (
            "contract_id",
            "question",
            "expected_answer",
            "expected_clause_category",
            "ground_truth_evidence",
            "jurisdiction",
        ):
            if not _is_non_empty_str(case[str_field]):
                raise DatasetValidationError(
                    f"Case '{case_id}' has missing or empty required field: {str_field}"
                )

        page_num = case["expected_page_number"]
        if not isinstance(page_num, int) or isinstance(page_num, bool) or page_num < 1:
            raise DatasetValidationError(
                f"Case '{case_id}' has invalid expected_page_number: {page_num!r}"
            )

        rule = case["playbook_rule"]
        if not isinstance(rule, dict) or not _is_non_empty_str(rule.get("standard_requirement")):
            raise DatasetValidationError(
                f"Case '{case_id}' playbook_rule must be an object with non-empty standard_requirement."
            )

        sev = str(case["expected_severity"]).upper()
        if sev not in VALID_SEVERITIES:
            raise DatasetValidationError(
                f"Case '{case_id}' has invalid expected_severity: {case['expected_severity']!r}"
            )

        contract_id = case["contract_id"]
        if contract_id not in contracts:
            raise DatasetValidationError(
                f"Case '{case_id}' references unknown contract_id '{contract_id}'."
            )
        contract_pages = contracts[contract_id].get("pages", [])
        max_page = max((int(p["page_number"]) for p in contract_pages), default=0)
        if page_num > max_page:
            raise DatasetValidationError(
                f"Case '{case_id}' expected_page_number={page_num} exceeds contract '{contract_id}' max page {max_page}."
            )


def load_benchmark_dataset(dataset_path: str | Path = DEFAULT_DATASET_PATH) -> LoadedBenchmark:
    ds_path = Path(dataset_path).resolve()
    if not ds_path.is_file():
        raise DatasetValidationError(f"Benchmark dataset file not found: {ds_path}")
    dataset = json.loads(ds_path.read_text(encoding="utf-8"))
    fixtures_rel = dataset.get("fixtures_file")
    if not _is_non_empty_str(fixtures_rel):
        raise DatasetValidationError("Benchmark dataset missing required field: fixtures_file")
    fx_path = (ds_path.parent / fixtures_rel).resolve()
    if not fx_path.is_file():
        raise DatasetValidationError(f"Benchmark fixtures file not found: {fx_path}")
    fixtures = json.loads(fx_path.read_text(encoding="utf-8"))
    contracts_list = fixtures.get("contracts")
    if not isinstance(contracts_list, list) or not contracts_list:
        raise DatasetValidationError("Fixtures file must contain a non-empty 'contracts' list.")
    contracts = {str(c["contract_id"]): c for c in contracts_list if isinstance(c, dict) and c.get("contract_id")}
    validate_benchmark_payload(dataset, contracts)
    return LoadedBenchmark(
        dataset_version=str(dataset["dataset_version"]),
        description=str(dataset.get("description", "")),
        label_source=str(dataset.get("label_source", "unspecified")),
        lawyer_reviewed=bool(dataset.get("lawyer_reviewed", False)),
        human_reviewer_notes=str(dataset.get("human_reviewer_notes", "")),
        dataset_path=str(ds_path),
        fixtures_path=str(fx_path),
        contracts=contracts,
        cases=list(dataset["cases"]),
    )


def render_contract_to_pdf(contract: dict[str, Any], output_path: Path) -> Path:
    """Render synthetic contract fixture pages to a PDF for real PyMuPDF parsing."""
    import fitz

    doc = fitz.open()
    try:
        for page_spec in sorted(contract.get("pages", []), key=lambda p: int(p["page_number"])):
            page = doc.new_page()
            rect = fitz.Rect(50, 50, 550, 770)
            page.insert_textbox(rect, str(page_spec.get("content", "")), fontsize=10)
        doc.save(str(output_path))
    finally:
        doc.close()
    return output_path
