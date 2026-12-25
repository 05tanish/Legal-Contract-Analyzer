"""Safe local benchmark for durable indexing and BM25-only graph stages.

The script forces an isolated temporary SQLite database, local in-memory
Qdrant, and BM25-only retrieval before importing the application. It never
uses credentials or external providers. See WORKER_DEPLOYMENT.md for production
benchmarks that require a staging environment.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime
from io import BytesIO
import json
import logging
import os
import statistics
import tempfile
import time


def _summary(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    p95_index = max(0, min(len(ordered) - 1, int(0.95 * len(ordered) + 0.999) - 1))
    return {
        "mean_ms": round(statistics.mean(ordered), 2),
        "p50_ms": round(statistics.median(ordered), 2),
        "p95_ms": round(ordered[p95_index], 2),
        "min_ms": round(ordered[0], 2),
        "max_ms": round(ordered[-1], 2),
    }


class _StageCollector(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.rows: list[dict] = []

    def emit(self, record):
        if record.name == "performance" and getattr(record, "duration_ms", None) is not None:
            self.rows.append({"stage": getattr(record, "stage", "unknown"),
                              "duration_ms": float(record.duration_ms)})


def _synthetic_pdf(page_count: int) -> bytes:
    import fitz

    document = fitz.open()
    text = (
        "Section 1. Limitation of Liability. The supplier's aggregate liability shall not exceed "
        "the fees paid in the prior twelve months. The supplier remains responsible for its "
        "confidentiality and indemnity obligations. Section 73 damages apply only where permitted."
    )
    for page_number in range(1, page_count + 1):
        page = document.new_page()
        page.insert_textbox(
            fitz.Rect(50, 50, 550, 760),
            f"Page {page_number}. {text} " * 4,
            fontsize=10,
        )
    return document.tobytes()


async def _run(runs: int) -> dict:
    with tempfile.TemporaryDirectory(prefix="contractiq-benchmark-") as temp_dir:
        database_path = os.path.join(temp_dir, "benchmark.sqlite")
        os.environ.update({
            "DATABASE_URL": f"sqlite+aiosqlite:///{database_path}",
            "QDRANT_URL": "http://127.0.0.1:6333",
            "QDRANT_API_KEY": "",
            "QDRANT_ALLOW_IN_MEMORY_FALLBACK": "true",
            "EMBEDDING_PROVIDER": "bm25",
            "ENVIRONMENT": "test",
            "OPENAI_API_KEY": "",
            "GROQ_API_KEY": "",
            "GEMINI_API_KEY": "",
            "CLOUDINARY_CLOUD_NAME": "",
            "CLOUDINARY_API_KEY": "",
            "CLOUDINARY_API_SECRET": "",
        })

        from starlette.datastructures import UploadFile
        from starlette.requests import Request
        from sqlalchemy import select
        from types import SimpleNamespace
        from unittest.mock import patch
        from app.api.v1.audit import _claim_audit_lease, _release_audit_lease
        from app.api.v1.contracts import upload_contract, _chunk_data_from_rows
        from app.core.config import settings
        from app.db.models import Contract, ContractChunk
        from app.db.session import AsyncSessionLocal, engine, init_db
        from app.schemas.audit import ExtractedFinding, GroupedExtractedFindings, GroupedRuleFinding
        from app.services.agents.nodes.extractor import extractor_node
        from app.services.agents.nodes.verifier import verifier_node
        from app.services.agents.workflow import audit_graph
        from workers.indexing_worker import process_next_indexing_job

        settings.UPLOAD_DIR = os.path.join(temp_dir, "uploads")
        await init_db()
        perf_logger = logging.getLogger("performance")
        prev_perf_level = perf_logger.level
        perf_logger.setLevel(logging.INFO)
        collector = _StageCollector()
        perf_logger.addHandler(collector)
        upload_response: dict[int, list[float]] = defaultdict(list)
        full_index: dict[int, list[float]] = defaultdict(list)
        end_to_end: dict[int, list[float]] = defaultdict(list)
        stages: dict[str, list[float]] = defaultdict(list)
        cold_vs_warm: dict[int, dict[str, float]] = {}
        memory_delta: list[int] = []
        medium_contract_id = None

        try:
            for page_count in (5, 15, 45):
                pdf = _synthetic_pdf(page_count)
                for run_number in range(runs):
                    request_id = f"bench-{page_count}-{run_number}"
                    request = Request({
                        "type": "http", "method": "POST", "path": "/api/v1/contracts/upload",
                        "headers": [(b"x-guest-session-id", b"benchmark-guest")],
                        "query_string": b"", "server": ("local", 80), "scheme": "http",
                        "state": {"request_id": request_id},
                    })
                    upload = UploadFile(filename=f"synthetic-{page_count}.pdf", file=BytesIO(pdf))
                    rss_before = __import__("psutil").Process().memory_info().rss
                    collector.rows.clear()
                    end_to_end_started = time.perf_counter()
                    started = time.perf_counter()
                    async with AsyncSessionLocal() as db:
                        contract = await upload_contract(request, upload, None, db)
                    response_ms = (time.perf_counter() - started) * 1000
                    upload_response[page_count].append(response_ms)
                    if contract.status != "PROCESSING" or not contract.indexing_job_id:
                        raise RuntimeError("Upload did not persist a durable indexing job")

                    index_started = time.perf_counter()
                    processed = await process_next_indexing_job("local-benchmark-worker")
                    if not processed:
                        raise RuntimeError("Indexing worker did not claim the queued job")
                    async with AsyncSessionLocal() as db:
                        indexed_contract = await db.get(Contract, contract.id)
                    if not indexed_contract or indexed_contract.status != "READY":
                        raise RuntimeError("Worker did not complete indexing successfully")
                    index_ms = (time.perf_counter() - index_started) * 1000
                    full_index[page_count].append(index_ms)
                    end_to_end[page_count].append((time.perf_counter() - end_to_end_started) * 1000)
                    memory_delta.append(__import__("psutil").Process().memory_info().rss - rss_before)
                    for row in collector.rows:
                        stages[row["stage"]].append(row["duration_ms"])
                    if page_count == 15 and run_number == 0:
                        medium_contract_id = contract.id
                cold_vs_warm[page_count] = {
                    "cold_upload_ms": round(upload_response[page_count][0], 2),
                    "warm_upload_mean_ms": round(statistics.mean(upload_response[page_count][1:] or upload_response[page_count]), 2),
                    "cold_index_ms": round(full_index[page_count][0], 2),
                    "warm_index_mean_ms": round(statistics.mean(full_index[page_count][1:] or full_index[page_count]), 2),
                }

            audit_samples: dict[int, list[float]] = defaultdict(list)
            audit_coverage: dict[int, list[float]] = defaultdict(list)
            async with AsyncSessionLocal() as db:
                result = await db.execute(select(ContractChunk).where(
                    ContractChunk.contract_id == medium_contract_id
                ).order_by(ContractChunk.chunk_index.asc()))
                chunks = _chunk_data_from_rows(result.scalars().all(), medium_contract_id)
            parent_map = {chunk["id"]: chunk["content"] for chunk in chunks if chunk["is_parent"]}
            contract_text = " ".join(chunk["content"] for chunk in chunks if not chunk["is_parent"])
            for rule_count in (5, 10, 20):
                rules = [{
                    "category": f"Rule {index + 1} Liability Section",
                    "standard_requirement": f"Review liability cap and Section {73 + index} damages",
                    "unacceptable_triggers": ["unlimited liability"],
                    "severity_if_violated": "HIGH",
                } for index in range(rule_count)]
                for run_number in range(runs):
                    state = {
                        "contract_id": medium_contract_id, "contract_text": contract_text,
                        "contract_type": "UNCLASSIFIED", "total_pages": 15,
                        "playbook_name": f"Synthetic {rule_count}-rule playbook",
                        "playbook_rules": rules, "all_chunks": chunks,
                        "parent_chunks_map": parent_map, "retrieved_contexts": {},
                        "legal_contexts": {}, "extracted_findings": [], "verified_findings": [],
                        "overall_risk_score": 0.0, "potential_risk_score": 0.0,
                        "potential_risk_count": 0, "review_complete": False,
                        "risk_level": "LOW", "executive_summary": "", "query_mode": "CONTRACT_ONLY",
                        "error": None, "request_id": f"audit-bench-{rule_count}-{run_number}",
                        "audit_id": f"audit-bench-{rule_count}-{run_number}",
                    }
                    collector.rows.clear()
                    started = time.perf_counter()
                    output = await audit_graph.ainvoke(state)
                    audit_samples[rule_count].append((time.perf_counter() - started) * 1000)
                    audit_coverage[rule_count].append(
                        float(output.get("audit_coverage", {}).get("successfully_retrieved_rules", 0))
                    )
                    for row in collector.rows:
                        stages[row["stage"]].append(row["duration_ms"])

            # Concurrent upload benchmark (3 concurrent uploads -> worker drain)
            concurrent_pdf = _synthetic_pdf(5)
            async def _concurrent_upload(idx: int) -> float:
                req = Request({
                    "type": "http", "method": "POST", "path": "/api/v1/contracts/upload",
                    "headers": [(b"x-guest-session-id", f"bench-conc-{idx}".encode("ascii"))],
                    "query_string": b"", "server": ("local", 80), "scheme": "http",
                    "state": {"request_id": f"bench-conc-{idx}"},
                })
                up = UploadFile(filename=f"conc-{idx}.pdf", file=BytesIO(concurrent_pdf))
                t0 = time.perf_counter()
                async with AsyncSessionLocal() as db:
                    await upload_contract(req, up, None, db)
                return (time.perf_counter() - t0) * 1000

            conc_upload_ms = await asyncio.gather(*(_concurrent_upload(i) for i in range(3)))
            while await process_next_indexing_job("local-benchmark-worker"):
                pass

            # Concurrent audit lease contention check
            async def _try_claim(worker_id: str) -> tuple[bool, float]:
                t0 = time.perf_counter()
                async with AsyncSessionLocal() as lease_db:
                    claimed = await _claim_audit_lease(lease_db, medium_contract_id, worker_id)
                return claimed, (time.perf_counter() - t0) * 1000

            lease_results = await asyncio.gather(
                _try_claim("bench-audit-1"),
                _try_claim("bench-audit-2"),
                _try_claim("bench-audit-3"),
            )
            winners = [idx for idx, (ok, _) in enumerate(lease_results) if ok]
            for idx in winners:
                await _release_audit_lease(medium_contract_id, f"bench-audit-{idx + 1}")

            # Simulated local extractor + verifier benchmark: ungrouped vs grouped (deterministic mock LLM)
            first_chunk = next((c for c in chunks if not c["is_parent"]), chunks[0])
            sim_quote = first_chunk["content"][:120]
            sim_page = int(first_chunk["page_number"] or 1)
            extraction_comparison: dict[str, dict] = {}
            for rule_count in (5, 10, 20):
                sim_rules = [{
                    "category": f"Rule {index + 1} Liability Section",
                    "standard_requirement": f"Review liability cap and Section {73 + index} damages",
                    "unacceptable_triggers": ["unlimited liability"],
                    "severity_if_violated": "HIGH",
                } for index in range(rule_count)]
                sim_outcomes = [{
                    "rule_id": f"rule_{index}:Rule {index + 1} Liability Section",
                    "category": f"Rule {index + 1} Liability Section",
                    "status": "SUCCESS",
                    "chunks": [first_chunk],
                } for index in range(rule_count)]
                sim_state = {
                    "contract_id": medium_contract_id, "contract_text": contract_text,
                    "contract_type": "UNCLASSIFIED", "total_pages": 15,
                    "playbook_name": f"Sim {rule_count}", "playbook_rules": sim_rules,
                    "all_chunks": chunks, "parent_chunks_map": parent_map,
                    "retrieval_rule_outcomes": sim_outcomes, "retrieved_contexts": {},
                    "legal_contexts": {}, "extracted_findings": [], "verified_findings": [],
                    "overall_risk_score": 0.0, "potential_risk_score": 0.0,
                    "potential_risk_count": 0, "review_complete": False,
                    "risk_level": "LOW", "executive_summary": "", "query_mode": "CONTRACT_ONLY",
                    "error": None, "request_id": f"sim-{rule_count}", "audit_id": f"sim-{rule_count}",
                }

                async def _run_sim(group_size: int) -> dict[str, float]:
                    total_prompt_chars = 0

                    async def _fake_create(*, response_model, messages, **kwargs):
                        nonlocal total_prompt_chars
                        user_msg = messages[-1]["content"]
                        total_prompt_chars += len(user_msg)
                        payload = json.loads(user_msg)
                        if response_model is GroupedExtractedFindings:
                            out = [
                                GroupedRuleFinding(
                                    rule_id=spec["rule_id"],
                                    finding=ExtractedFinding(
                                        clause_category=spec["category"], severity="HIGH",
                                        original_text=sim_quote, page_number=sim_page,
                                        section_reference="Section 1",
                                        playbook_rule=spec["standard_requirement"],
                                        deviation_explanation="Synthetic deviation",
                                        proposed_redline="Cap liability", confidence_score=0.95,
                                    ),
                                )
                                for spec in payload["rules"]
                            ]
                            res = GroupedExtractedFindings(findings=out)
                        else:
                            res = ExtractedFinding(
                                clause_category=payload["rule"]["category"], severity="HIGH",
                                original_text=sim_quote, page_number=sim_page,
                                section_reference="Section 1",
                                playbook_rule=payload["rule"]["standard_requirement"],
                                deviation_explanation="Synthetic deviation",
                                proposed_redline="Cap liability", confidence_score=0.95,
                            )
                        res._raw_response = SimpleNamespace(usage=SimpleNamespace(
                            prompt_tokens=max(1, len(user_msg) // 4), completion_tokens=80 * (len(payload.get("rules", [1])))
                        ))
                        return res

                    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create)))
                    with patch.object(settings, "EXTRACTION_GROUP_SIZE", group_size), \
                         patch.object(settings, "OPENAI_API_KEY", "sk-benchmark-mock"), \
                         patch("app.services.agents.nodes.extractor.llm_router.get_structured_client",
                               return_value=(fake_client, "mock-model")):
                        t_ext = time.perf_counter()
                        ext_out = await extractor_node(sim_state)
                        ext_ms = (time.perf_counter() - t_ext) * 1000
                        ver_state = {**sim_state, "extracted_findings": ext_out["extracted_findings"]}
                        t_ver = time.perf_counter()
                        ver_out = await verifier_node(ver_state)
                        ver_ms = (time.perf_counter() - t_ver) * 1000
                    cov = ext_out["audit_coverage"]
                    return {
                        "llm_calls": cov["llm_calls"],
                        "grouped_calls": cov["grouped_calls"],
                        "prompt_chars": total_prompt_chars,
                        "input_tokens": cov["input_tokens"],
                        "output_tokens": cov["output_tokens"],
                        "extraction_ms": round(ext_ms, 2),
                        "verification_ms": round(ver_ms, 2),
                        "verified_findings": sum(1 for f in ver_out["verified_findings"] if f["is_verified"]),
                    }

                extraction_comparison[str(rule_count)] = {
                    "per_rule_baseline": await _run_sim(1),
                    "grouped_optimized": await _run_sim(2),
                }

            return {
                "scope": "local synthetic route/worker and BM25-only LangGraph; no remote providers",
                "runs_per_scenario": runs,
                "upload_response": {str(pages): _summary(values) for pages, values in upload_response.items()},
                "complete_indexing": {str(pages): _summary(values) for pages, values in full_index.items()},
                "upload_to_ready": {str(pages): _summary(values) for pages, values in end_to_end.items()},
                "cold_vs_warm_indexing": {str(pages): vals for pages, vals in cold_vs_warm.items()},
                "concurrent_uploads_3": _summary(list(conc_upload_ms)),
                "concurrent_audit_lease_3": {
                    "winners": len(winners),
                    "mean_claim_ms": round(statistics.mean(ms for _, ms in lease_results), 2),
                    "max_claim_ms": round(max(ms for _, ms in lease_results), 2),
                },
                "audit_bm25_only": {
                    str(count): {**_summary(values),
                                 "mean_successfully_retrieved_rules": round(statistics.mean(audit_coverage[count]), 2)}
                    for count, values in audit_samples.items()
                },
                "simulated_extraction_and_verification": extraction_comparison,
                "stage_mean_ms": {stage: round(statistics.mean(values), 2) for stage, values in stages.items() if values},
                "stage_p50_ms": {stage: round(statistics.median(values), 2) for stage, values in stages.items() if values},
                "rss_delta_mean_bytes": round(statistics.mean(memory_delta)) if memory_delta else 0,
                "llm_calls": 0,
                "embedding_api_calls": 0,
                "qdrant_network_calls": 0,
                "note": "Route timings exclude real HTTP/TLS/Cloudinary. Indexing uses the real local parser/chunker and BM25-only worker. Audit and extraction comparison use local BM25 and an in-process deterministic structured LLM mock; not comparable to live remote provider latency.",
            }
        finally:
            perf_logger.removeHandler(collector)
            perf_logger.setLevel(prev_perf_level)
            await engine.dispose()


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=5)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    print(json.dumps(asyncio.run(_run(args.runs)), indent=2))


if __name__ == "__main__":
    main()
