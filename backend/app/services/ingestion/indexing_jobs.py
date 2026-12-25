from __future__ import annotations

from datetime import datetime, timedelta
import os
import random
import time
import uuid

from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Contract, IndexingJob


def utc_now() -> datetime:
    return datetime.utcnow()


async def enqueue_indexing_job(
    db: AsyncSession,
    contract: Contract,
    request_id: str,
    *,
    max_attempts: int = 5,
    is_new_contract: bool = False,
) -> IndexingJob:
    """Create the single durable indexing job associated with a contract."""
    contract_id = contract.id
    if not is_new_contract:
        result = await db.execute(select(IndexingJob).where(IndexingJob.contract_id == contract_id))
        existing = result.scalars().first()
        if existing:
            return existing
    now = utc_now()
    job = IndexingJob(
        id=str(uuid.uuid4()), contract_id=contract_id, status="PENDING",
        attempt_count=0, max_attempts=max_attempts, available_at=now,
        request_id=request_id, created_at=now, updated_at=now,
    )
    db.add(job)
    contract.status = "PROCESSING"
    contract.error_message = None
    contract.updated_at = now
    try:
        await db.flush()
        return job
    except IntegrityError:
        await db.rollback()
        result = await db.execute(select(IndexingJob).where(IndexingJob.contract_id == contract_id))
        existing = result.scalars().first()
        if existing:
            await db.execute(
                update(Contract)
                .where(Contract.id == contract_id, Contract.status != "READY")
                .values(status="PROCESSING", error_message=None, updated_at=now)
            )
            return existing
        raise


async def recover_orphaned_uploads(db: AsyncSession, *, older_than_seconds: int = 300) -> int:
    """Recreate queue rows after a web process died between contract/job commits."""
    cutoff = utc_now() - timedelta(seconds=max(60, older_than_seconds))
    has_job = exists(select(IndexingJob.id).where(IndexingJob.contract_id == Contract.id))
    result = await db.execute(select(Contract).where(
        Contract.status.in_(("UPLOADING", "PROCESSING")), Contract.created_at <= cutoff, ~has_job,
    ).limit(100))
    contracts = result.scalars().all()
    for contract in contracts:
        await enqueue_indexing_job(db, contract, f"recovered:{contract.id}")
    if contracts:
        await db.commit()
    return len(contracts)


async def claim_next_indexing_job(
    db: AsyncSession, worker_id: str, *, lease_seconds: int | None = None
) -> dict | None:
    """Atomically lease one due or abandoned job; safe across worker processes."""
    now = utc_now()
    lease_seconds = max(30, lease_seconds or settings.INDEXING_JOB_LEASE_SECONDS)
    due = or_(
        and_(IndexingJob.status.in_(("PENDING", "RETRY_WAIT")), IndexingJob.available_at <= now),
        and_(IndexingJob.status == "RUNNING", IndexingJob.lease_expires_at <= now),
    )

    # Terminalize exhausted jobs, including workers that died on their final
    # attempt. Conditional updates keep competing workers from racing status.
    exhausted_result = await db.execute(
        select(IndexingJob.id, IndexingJob.contract_id).where(
            due, IndexingJob.attempt_count >= IndexingJob.max_attempts
        ).limit(16)
    )
    for job_id, contract_id in exhausted_result.all():
        result = await db.execute(
            update(IndexingJob).where(
                IndexingJob.id == job_id, due,
                IndexingJob.attempt_count >= IndexingJob.max_attempts,
            ).values(status="FAILED", lease_owner=None, lease_expires_at=None,
                     last_error="retry_limit_exceeded", updated_at=now)
        )
        if result.rowcount:
            await db.execute(
                update(Contract).where(Contract.id == contract_id, Contract.status != "READY")
                .values(status="FAILED", error_message="Indexing failed after retry limit.")
            )

    candidate = await db.execute(
        select(IndexingJob.id).where(due, IndexingJob.attempt_count < IndexingJob.max_attempts)
        .order_by(IndexingJob.available_at.asc(), IndexingJob.created_at.asc()).limit(1)
    )
    job_id = candidate.scalar_one_or_none()
    if not job_id:
        await db.commit()
        return None

    lease_until = now + timedelta(seconds=lease_seconds)
    claim = await db.execute(
        update(IndexingJob).where(
            IndexingJob.id == job_id, due,
            IndexingJob.attempt_count < IndexingJob.max_attempts,
        ).values(status="RUNNING", attempt_count=IndexingJob.attempt_count + 1,
                 lease_owner=worker_id, lease_expires_at=lease_until, updated_at=now)
    )
    if not claim.rowcount:
        await db.commit()
        return None
    await db.commit()

    result = await db.execute(select(IndexingJob).where(
        IndexingJob.id == job_id, IndexingJob.lease_owner == worker_id
    ))
    job = result.scalars().first()
    if not job:
        return None
    queue_wait_ms = (
        round(max(0.0, (now - job.created_at).total_seconds() * 1000), 2)
        if job.created_at else 0.0
    )
    return {
        "id": job.id, "contract_id": job.contract_id, "attempt_count": job.attempt_count,
        "max_attempts": job.max_attempts, "request_id": job.request_id or job.id,
        "lease_owner": worker_id, "queue_wait_ms": queue_wait_ms,
    }


async def renew_indexing_lease(
    db: AsyncSession, job_id: str, worker_id: str, *, lease_seconds: int | None = None
) -> bool:
    now = utc_now()
    result = await db.execute(
        update(IndexingJob).where(
            IndexingJob.id == job_id, IndexingJob.status == "RUNNING",
            IndexingJob.lease_owner == worker_id,
            IndexingJob.lease_expires_at > now,
        ).values(lease_expires_at=now + timedelta(seconds=max(
            30, lease_seconds or settings.INDEXING_JOB_LEASE_SECONDS
        )), updated_at=now)
    )
    await db.commit()
    return bool(result.rowcount)


async def retry_or_fail_indexing_job(
    db: AsyncSession, job_id: str, contract_id: str, worker_id: str,
    attempt_count: int, max_attempts: int, stage: str,
) -> bool:
    """Record a safe failure and schedule bounded exponential retry."""
    now = utc_now()
    terminal = attempt_count >= max_attempts
    delay = min(900.0, 5.0 * (2 ** max(0, attempt_count - 1))) * random.uniform(0.8, 1.2)
    status = "FAILED" if terminal else "RETRY_WAIT"
    result = await db.execute(
        update(IndexingJob).where(
            IndexingJob.id == job_id, IndexingJob.status == "RUNNING",
            IndexingJob.lease_owner == worker_id,
        ).values(status=status, available_at=now if terminal else now + timedelta(seconds=delay),
                 lease_owner=None, lease_expires_at=None,
                 last_error=(stage or "indexing_failed")[:100], updated_at=now)
    )
    if result.rowcount:
        await db.execute(
            update(Contract).where(Contract.id == contract_id, Contract.status != "READY")
            .values(status="FAILED" if terminal else "PROCESSING",
                    error_message=(f"Indexing failed during {stage}." if terminal else None))
        )
    await db.commit()
    return bool(result.rowcount)


async def complete_indexing_job_in_transaction(
    db: AsyncSession, job_id: str, worker_id: str, *, lease_seconds: int | None = None
) -> bool:
    """Complete a still-owned lease in the same transaction as contract READY."""
    now = utc_now()
    result = await db.execute(
        update(IndexingJob).where(
            IndexingJob.id == job_id, IndexingJob.status == "RUNNING",
            IndexingJob.lease_owner == worker_id, IndexingJob.lease_expires_at > now,
        ).values(status="COMPLETED", lease_owner=None, lease_expires_at=None,
                 last_error=None, completed_at=now, updated_at=now)
    )
    return bool(result.rowcount)


async def cleanup_abandoned_temp_files(
    db: AsyncSession, upload_dir: str | None = None, *, older_than_seconds: int = 1800
) -> int:
    """Remove stale files in UPLOAD_DIR that are not referenced by any contract row."""
    target_dir = os.path.abspath(upload_dir or settings.UPLOAD_DIR)
    if not os.path.isdir(target_dir):
        return 0
    cutoff = time.time() - max(60, older_than_seconds)
    result = await db.execute(select(Contract.file_path))
    active_paths = {
        os.path.abspath(candidate)
        for row in result.scalars().all()
        for candidate in (row if isinstance(row, (str, bytes, os.PathLike)) else getattr(row, "file_path", None),)
        if candidate and isinstance(candidate, (str, bytes, os.PathLike))
    }
    active_names = {os.path.basename(path) for path in active_paths}
    removed = 0
    try:
        with os.scandir(target_dir) as entries:
            for entry in entries:
                if not entry.is_file() or entry.name.startswith("."):
                    continue
                try:
                    stat = entry.stat()
                    if stat.st_mtime > cutoff:
                        continue
                    full_path = os.path.abspath(entry.path)
                    if full_path in active_paths or entry.name in active_names:
                        continue
                    os.remove(full_path)
                    removed += 1
                except OSError:
                    continue
    except OSError:
        return removed
    return removed
