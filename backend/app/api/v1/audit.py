from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from datetime import datetime, timedelta
from collections.abc import Awaitable, Callable
from typing import Optional

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.observability import profile_stage
from app.core.config import settings
from app.core.security import (
    get_client_guest_session_id,
    get_current_user_optional,
    get_current_user_required,
    security,
    validate_contract_access,
)
from app.db.models import AuditReport, Contract, ContractChunk, RiskFinding
from app.db.session import AsyncSessionLocal, get_db
from app.schemas.audit import AuditReportResponse
from app.services.agents.workflow import audit_graph

logger = logging.getLogger(__name__)
router = APIRouter()
PLAYBOOK_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../playbooks"))

ProgressCallback = Callable[[dict], Awaitable[None]]
_lock_registry_guard = asyncio.Lock()
_contract_audit_locks: dict[str, tuple[asyncio.Lock, int]] = {}


def get_default_playbook_rules():
    default_path = os.path.join(PLAYBOOK_DIR, "standard_nda.yaml")
    if os.path.exists(default_path):
        with open(default_path, "r", encoding="utf-8") as playbook_file:
            data = yaml.safe_load(playbook_file) or {}
            return data.get("name", "Standard NDA Playbook"), data.get("rules", [])
    return "Generic Commercial Playbook", []


async def _claim_audit_lease(db: AsyncSession, contract_id: str, owner: str) -> bool:
    now = datetime.utcnow()
    result = await db.execute(
        update(Contract).where(
            Contract.id == contract_id,
            or_(Contract.audit_lease_owner.is_(None),
                Contract.audit_lease_expires_at.is_(None),
                Contract.audit_lease_expires_at <= now),
        ).values(audit_lease_owner=owner,
                 audit_lease_expires_at=now + timedelta(seconds=max(30, settings.AUDIT_LEASE_SECONDS)))
    )
    await db.commit()
    return bool(result.rowcount)


async def _renew_audit_lease(
    contract_id: str, owner: str, stopped: asyncio.Event, audit_id: str
) -> None:
    interval = max(10.0, settings.AUDIT_LEASE_SECONDS / 3)
    while not stopped.is_set():
        try:
            await asyncio.wait_for(stopped.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        try:
            async with AsyncSessionLocal() as lease_db:
                now = datetime.utcnow()
                result = await lease_db.execute(
                    update(Contract).where(
                        Contract.id == contract_id, Contract.audit_lease_owner == owner,
                        Contract.audit_lease_expires_at > now,
                    ).values(audit_lease_expires_at=now + timedelta(
                        seconds=max(30, settings.AUDIT_LEASE_SECONDS)
                    ))
                )
                await lease_db.commit()
            if not result.rowcount:
                logger.error("audit_lease_lost", extra={
                    "contract_id": contract_id, "stage": "audit_lease_renewal",
                    "audit_id": audit_id, "safe_error_message": "Audit lease is no longer owned by this request",
                })
                return
        except Exception as exc:
            # The final report transaction validates ownership and expiry. A
            # temporary heartbeat error therefore cannot allow stale writes.
            logger.warning("audit_lease_renewal_failed", extra={
                "contract_id": contract_id, "stage": "audit_lease_renewal",
                "audit_id": audit_id, "exception_class": type(exc).__name__,
            })


async def _release_audit_lease(contract_id: str, owner: str) -> None:
    try:
        async with AsyncSessionLocal() as lease_db:
            await lease_db.execute(
                update(Contract).where(
                    Contract.id == contract_id, Contract.audit_lease_owner == owner,
                ).values(audit_lease_owner=None, audit_lease_expires_at=None)
            )
            await lease_db.commit()
    except Exception as exc:
        logger.warning("audit_lease_release_failed", extra={
            "contract_id": contract_id, "stage": "audit_lease_release",
            "audit_id": owner, "exception_class": type(exc).__name__,
        })


@contextlib.asynccontextmanager
async def _audit_execution_guard(contract_id: str, db: AsyncSession, audit_id: str = "unknown"):
    async with _lock_registry_guard:
        lock, users = _contract_audit_locks.get(contract_id, (asyncio.Lock(), 0))
        _contract_audit_locks[contract_id] = (lock, users + 1)
        if lock.locked():
            if users:
                _contract_audit_locks[contract_id] = (lock, users)
            else:
                _contract_audit_locks.pop(contract_id, None)
            raise HTTPException(status_code=409, detail="An audit is already running for this contract.")
        await lock.acquire()
    lease_owner = str(uuid.uuid4())
    renewer = None
    try:
        if isinstance(db, AsyncSession):
            try:
                with profile_stage("audit_lease_acquisition", audit_id, audit_id=audit_id,
                                   contract_id=contract_id):
                    claimed = await _claim_audit_lease(db, contract_id, lease_owner)
            except Exception:
                await db.rollback()
                raise
            if not claimed:
                raise HTTPException(status_code=409, detail="An audit is already running for this contract.")
            stopped = asyncio.Event()
            renewer = asyncio.create_task(_renew_audit_lease(contract_id, lease_owner, stopped, audit_id))
            yield lease_owner
        else:
            # Minimal test doubles use the per-process lock only. Production
            # FastAPI dependencies are AsyncSession instances and use DB leases.
            yield None
    finally:
        if renewer:
            stopped.set()
            renewer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renewer
            await _release_audit_lease(contract_id, lease_owner)
        lock.release()
        async with _lock_registry_guard:
            current_lock, users = _contract_audit_locks.get(contract_id, (lock, 1))
            if current_lock is lock and users <= 1:
                _contract_audit_locks.pop(contract_id, None)
            elif current_lock is lock:
                _contract_audit_locks[contract_id] = (lock, users - 1)


async def _load_contract(contract_id: str, db: AsyncSession) -> Contract:
    result = await db.execute(select(Contract).where(Contract.id == contract_id))
    contract = result.scalars().first()
    if not contract:
        raise HTTPException(status_code=404, detail="We could not find the requested contract document.")
    return contract


def _initial_state(contract: Contract, chunks: list[ContractChunk], request_id: str, audit_id: str) -> dict:
    chunks_data = [{
        "id": chunk.id,
        "page_number": chunk.page_number,
        "chunk_index": getattr(chunk, "chunk_index", 0),
        "section_title": chunk.section_title,
        "content": chunk.content,
        "parent_id": chunk.parent_id,
        "is_parent": bool(chunk.is_parent),
    } for chunk in chunks]
    parent_map = {chunk["id"]: chunk["content"] for chunk in chunks_data if chunk["is_parent"]}
    full_text = " ".join(chunk["content"] for chunk in chunks_data if not chunk["is_parent"])
    playbook_name, rules = get_default_playbook_rules()
    return {
        "contract_id": contract.id,
        "contract_text": full_text,
        "contract_type": contract.contract_type,
        "total_pages": contract.total_pages or 0,
        "playbook_name": playbook_name,
        "playbook_rules": rules,
        "all_chunks": chunks_data,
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
        "request_id": request_id,
        "audit_id": audit_id,
        "error": None,
    }


async def _run_graph(initial_state: dict, progress: ProgressCallback | None = None) -> dict:
    request_id = initial_state.get("request_id", "unknown")
    audit_id = initial_state.get("audit_id", "unknown")
    if progress is None:
        with profile_stage("audit_workflow", request_id, audit_id=audit_id):
            return await audit_graph.ainvoke(initial_state)

    state = dict(initial_state)
    stages = {
        "triage": (15, "Classifying contract"),
        "retriever": (35, "Retrieving evidence for playbook rules"),
        "skip_to_summary": (75, "Summarizing incomplete rule coverage"),
        "extractor": (65, "Reviewing retrieved contract evidence"),
        "verifier": (82, "Verifying complete quotations and page citations"),
        "redline": (92, "Calculating confirmed and potential risk"),
    }
    with profile_stage("audit_workflow", request_id, audit_id=audit_id):
        async for update in audit_graph.astream(initial_state, stream_mode="updates"):
            for node_name, node_result in update.items():
                if isinstance(node_result, dict):
                    state.update(node_result)
                percentage, message = stages.get(node_name, (0, "Audit stage completed"))
                await progress({"status": node_name.upper(), "progress": percentage, "message": message})
    return state


async def _persist_audit_result(
    contract_id: str, audit_id: str, result_state: dict, started_at: float,
    request_id: str, db: AsyncSession, lease_owner: str | None = None,
) -> AuditReport:
    audit_report = AuditReport(
        id=audit_id,
        contract_id=contract_id,
        overall_risk_score=result_state["overall_risk_score"],
        risk_level=result_state["risk_level"],
        executive_summary=result_state["executive_summary"],
        status="COMPLETED" if result_state.get("review_complete", False) else "PARTIAL",
        coverage_json=result_state.get("audit_coverage", {}),
        potential_risk_score=result_state.get("potential_risk_score", 0.0),
        potential_risk_count=result_state.get("potential_risk_count", 0),
        review_complete=result_state.get("review_complete", False),
        latency_ms=round((time.perf_counter() - started_at) * 1000.0, 2),
        cost_usd=None,
    )
    try:
        if lease_owner:
            now = datetime.utcnow()
            lease_update = await db.execute(
                update(Contract).where(
                    Contract.id == contract_id,
                    Contract.audit_lease_owner == lease_owner,
                    Contract.audit_lease_expires_at > now,
                ).values(audit_lease_expires_at=now + timedelta(
                    seconds=max(30, settings.AUDIT_LEASE_SECONDS)
                ))
            )
            if not lease_update.rowcount:
                raise HTTPException(
                    status_code=409,
                    detail="The audit lease expired before the report could be saved. Please run the audit again.",
                )
        with profile_stage("audit_report_persistence", request_id, audit_id=audit_id):
            db.add(audit_report)
            await db.flush()
        findings = []
        for finding in result_state.get("verified_findings", []):
            try:
                page_number = max(1, int(finding.get("page_number", 1) or 1))
            except (ValueError, TypeError):
                page_number = 1
            findings.append(RiskFinding(
                audit_id=audit_report.id,
                clause_category=finding.get("clause_category") or "General",
                severity=finding.get("severity") or "LOW",
                original_text=finding.get("original_text") or "",
                page_number=page_number,
                section_reference=finding.get("section_reference"),
                playbook_rule=finding.get("playbook_rule"),
                deviation_explanation=finding.get("deviation_explanation"),
                proposed_redline=finding.get("proposed_redline"),
                is_verified=bool(finding.get("is_verified", False)),
                confidence_score=float(finding.get("confidence_score", 1.0) or 0.0),
                verification_status=finding.get("verification_status", "UNVERIFIED"),
                verification_method=finding.get("verification_method"),
                matched_source_evidence=finding.get("matched_source_evidence"),
                verification_confidence=float(finding.get("verification_confidence", 0.0) or 0.0),
                analysis_method=finding.get("analysis_method", "llm"),
                document_match_found=bool(finding.get("document_match_found", False)),
                document_match_pages=finding.get("document_match_pages", []),
            ))
        with profile_stage("finding_persistence", request_id, audit_id=audit_id, item_count=len(findings)):
            db.add_all(findings)
            await db.commit()
    except BaseException:
        await db.rollback()
        raise

    final_result = await db.execute(
        select(AuditReport).where(AuditReport.id == audit_report.id)
        .options(selectinload(AuditReport.findings))
    )
    return final_result.scalars().first()


async def _execute_audit(
    contract: Contract, request_id: str, audit_id: str, db: AsyncSession,
    progress: ProgressCallback | None = None, lease_owner: str | None = None,
) -> AuditReport:
    started = time.perf_counter()
    with profile_stage("audit_chunk_load", request_id, audit_id=audit_id):
        chunk_result = await db.execute(
            select(ContractChunk).where(ContractChunk.contract_id == contract.id)
            .order_by(ContractChunk.chunk_index.asc())
        )
        db_chunks = chunk_result.scalars().all()

    if not db_chunks:
        from app.api.v1.contracts import ContractIndexingError, _index_contract
        try:
            await _index_contract(contract, db, request_id)
            chunk_result = await db.execute(
                select(ContractChunk).where(ContractChunk.contract_id == contract.id)
                .order_by(ContractChunk.chunk_index.asc())
            )
            db_chunks = chunk_result.scalars().all()
        except ContractIndexingError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Document indexing failed during {exc.stage}; retry indexing before auditing.",
                headers={"X-Contract-ID": contract.id},
            ) from exc
    if not db_chunks:
        raise HTTPException(status_code=400, detail="Unable to extract readable text from this document.")

    initial_state = _initial_state(contract, db_chunks, request_id, audit_id)
    # End the chunk-loading transaction before the graph makes network calls.
    # Audit exclusivity is maintained by the separately renewed contract lease.
    await db.commit()
    result_state = await _run_graph(initial_state, progress)
    return await _persist_audit_result(
        contract.id, audit_id, result_state, started, request_id, db, lease_owner
    )


async def _authorize_audit_request(
    contract_id: str, request: Request, db: AsyncSession, *, auth,
    require_user: bool,
) -> tuple[Contract, object]:
    user = (await get_current_user_required(auth, db) if require_user
            else await get_current_user_optional(auth, db))
    if not user:
        raise HTTPException(
            status_code=403,
            detail="Full multi-agent legal audits require a registered account. Please sign in or register.",
            headers={"X-Auth-Required": "true"},
        )
    contract = await _load_contract(contract_id, db)
    validate_contract_access(contract, user, get_client_guest_session_id(request))
    if contract.status != "READY":
        raise HTTPException(
            status_code=409,
            detail=f"This contract is not ready for audit (status: {contract.status}). Complete indexing first.",
        )
    return contract, user


@router.post("/{contract_id}", response_model=AuditReportResponse)
async def run_contract_audit(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    """Run one authenticated audit and persist the report once."""
    request_id = getattr(request.state, "request_id", "unknown")
    contract, _user = await _authorize_audit_request(contract_id, request, db, auth=auth, require_user=False)
    audit_id = str(uuid.uuid4())
    async with _audit_execution_guard(contract_id, db, audit_id) as lease_owner:
        return await _execute_audit(contract, request_id, audit_id, db, lease_owner=lease_owner)


@router.get("/{contract_id}/latest", response_model=AuditReportResponse)
async def get_latest_audit(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    current_user = await get_current_user_optional(auth, db)
    contract = await _load_contract(contract_id, db)
    validate_contract_access(contract, current_user, get_client_guest_session_id(request))
    result = await db.execute(
        select(AuditReport).where(AuditReport.contract_id == contract_id)
        .options(selectinload(AuditReport.findings)).order_by(AuditReport.created_at.desc())
    )
    audit = result.scalars().first()
    if not audit:
        raise HTTPException(status_code=404, detail="No review report has been generated for this contract yet.")
    return audit


@router.get("/{contract_id}/stream")
async def stream_contract_audit(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    """Execute the real graph and stream node completion events as SSE."""
    contract, _user = await _authorize_audit_request(contract_id, request, db, auth=auth, require_user=True)
    request_id = getattr(request.state, "request_id", "unknown")
    audit_id = str(uuid.uuid4())

    async def event_generator():
        stream_started = time.perf_counter()
        first_progress_logged = False
        first_result_logged = False
        last_emitted: tuple[str, int] | None = None
        stream_outcome = "ok"
        queue: asyncio.Queue = asyncio.Queue()

        async def emit(event: dict):
            nonlocal first_progress_logged, first_result_logged, last_emitted
            event_key = (str(event.get("status", "")), int(event.get("progress", 0)))
            if last_emitted == event_key:
                return
            last_emitted = event_key
            if not first_progress_logged:
                first_progress_logged = True
                logger.info("audit_stream_first_progress_event", extra={
                    "request_id": request_id, "audit_id": audit_id, "contract_id": contract_id,
                    "stage": "sse_first_progress_event",
                    "duration_ms": round((time.perf_counter() - stream_started) * 1000, 2),
                })
            if not first_result_logged and event_key[0] in ("EXTRACTOR", "VERIFIER"):
                first_result_logged = True
                logger.info("audit_stream_first_useful_result", extra={
                    "request_id": request_id, "audit_id": audit_id, "contract_id": contract_id,
                    "stage": "sse_first_useful_result",
                    "duration_ms": round((time.perf_counter() - stream_started) * 1000, 2),
                })
            queue.put_nowait(event)

        async def run():
            nonlocal stream_outcome
            try:
                async with _audit_execution_guard(contract_id, db, audit_id) as lease_owner:
                    report = await _execute_audit(
                        contract, request_id, audit_id, db, emit, lease_owner=lease_owner
                    )
                serialized_report = AuditReportResponse.model_validate(report).model_dump(mode="json")
                queue.put_nowait({
                    "status": report.status,
                    "progress": 100,
                    "message": "Audit report persisted.",
                    "audit_id": report.id,
                    "review_complete": report.review_complete,
                    "coverage": serialized_report.get("coverage"),
                    "report": serialized_report,
                })
                logger.info("audit_stream_report_persisted", extra={
                    "request_id": request_id, "audit_id": audit_id, "contract_id": contract_id,
                    "stage": "sse_final_report", "status_code": 200,
                    "duration_ms": round((time.perf_counter() - stream_started) * 1000, 2),
                })
            except asyncio.CancelledError:
                raise
            except HTTPException as exc:
                stream_outcome = "error"
                queue.put_nowait({"status": "FAILED", "message": exc.detail})
            except Exception as exc:
                stream_outcome = "error"
                logger.exception("streamed_audit_failed", extra={
                    "request_id": request_id, "audit_id": audit_id, "contract_id": contract_id,
                    "stage": "audit_execution", "exception_class": type(exc).__name__,
                })
                queue.put_nowait({"status": "FAILED", "message": "Audit failed. Check server logs for details."})
            finally:
                queue.put_nowait(None)

        yield f"data: {json.dumps({'status': 'STARTING', 'progress': 0, 'message': 'Audit workflow starting.'})}\n\n"
        task = asyncio.create_task(run())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if event is None:
                    break
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            await task
        except (asyncio.CancelledError, GeneratorExit):
            stream_outcome = "disconnected"
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            raise
        finally:
            if not task.done():
                stream_outcome = "disconnected"
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            logger.info("audit_stream_finished", extra={
                "request_id": request_id, "audit_id": audit_id, "contract_id": contract_id,
                "stage": "sse_stream_duration", "outcome": stream_outcome,
                "duration_ms": round((time.perf_counter() - stream_started) * 1000, 2),
            })

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
    })
