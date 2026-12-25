"""Durable PostgreSQL/SQLite-backed PDF indexing worker.

Run as a separate process with ``python -m workers.indexing_worker``. Jobs are
stored in the application's database; Redis/Celery are not required.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import time
import uuid

from sqlalchemy import select

from app.api.v1.contracts import ContractIndexingError, StaleIndexingLease, _index_contract
from app.core.config import settings
from app.core.observability import configure_logging, profile_stage
from app.db.models import Contract
from app.db import session as db_session
from app.db.session import AsyncSessionLocal, init_db
from app.services.ingestion.indexing_jobs import (
    claim_next_indexing_job,
    cleanup_abandoned_temp_files,
    recover_orphaned_uploads,
    renew_indexing_lease,
    retry_or_fail_indexing_job,
)

logger = logging.getLogger("contract_indexing_worker")


async def _renew_lease(job: dict, stop: asyncio.Event) -> None:
    interval = max(10.0, settings.INDEXING_JOB_LEASE_SECONDS / 3)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        try:
            async with AsyncSessionLocal() as db:
                renewed = await renew_indexing_lease(db, job["id"], job["lease_owner"])
            if not renewed:
                logger.error("indexing_job_lease_lost", extra={
                    "contract_id": job["contract_id"], "stage": "lease_renewal",
                    "safe_error_message": "Worker lease was no longer owned by this process",
                })
                return
        except Exception as exc:
            # Temporary DB errors are retried at the next heartbeat. Final
            # indexing completion still checks lease ownership transactionally.
            logger.warning("indexing_job_lease_renewal_failed", extra={
                "contract_id": job["contract_id"], "stage": "lease_renewal",
                "exception_class": type(exc).__name__,
            })


async def process_next_indexing_job(worker_id: str) -> bool:
    claim_started = time.perf_counter()
    async with AsyncSessionLocal() as db:
        job = await claim_next_indexing_job(db, worker_id)
    claim_ms = round((time.perf_counter() - claim_started) * 1000, 2)
    if not job:
        return False

    job_started = time.perf_counter()
    queue_wait_ms = float(job.get("queue_wait_ms", 0.0))
    logger.info("indexing_job_claimed", extra={
        "request_id": job["request_id"], "contract_id": job["contract_id"],
        "job_id": job["id"], "worker_id": worker_id, "pid": os.getpid(),
        "stage": "job_claim", "duration_ms": claim_ms, "queue_wait_ms": queue_wait_ms,
        "retry_attempt": job["attempt_count"], "outcome": "ok",
    })
    stop_heartbeat = asyncio.Event()
    heartbeat = asyncio.create_task(_renew_lease(job, stop_heartbeat))
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Contract).where(Contract.id == job["contract_id"]))
            contract = result.scalars().first()
            if not contract:
                await retry_or_fail_indexing_job(
                    db, job["id"], job["contract_id"], worker_id,
                    job["attempt_count"], job["max_attempts"], "contract_missing",
                )
                return True
            with profile_stage(
                "job_finalization", job["request_id"], contract_id=job["contract_id"],
                job_id=job["id"], worker_id=worker_id, pid=os.getpid(),
                retry_attempt=job["attempt_count"],
            ):
                await _index_contract(
                    contract, db, job["request_id"], indexing_job_id=job["id"],
                    indexing_lease_owner=worker_id,
                )
            total_ms = round((time.perf_counter() - job_started) * 1000, 2)
            logger.info("indexing_job_completed", extra={
                "request_id": job["request_id"], "contract_id": job["contract_id"],
                "job_id": job["id"], "worker_id": worker_id, "pid": os.getpid(),
                "stage": "indexing_complete", "retry_attempt": job["attempt_count"],
                "duration_ms": total_ms, "queue_wait_ms": queue_wait_ms, "outcome": "ok",
            })
    except asyncio.CancelledError:
        # Leave RUNNING lease intact. Another worker recovers after expiry.
        raise
    except StaleIndexingLease:
        logger.warning("stale_indexing_worker_stopped", extra={
            "request_id": job["request_id"], "contract_id": job["contract_id"],
            "job_id": job["id"], "worker_id": worker_id, "pid": os.getpid(),
            "stage": "indexing_lease_validation",
        })
    except Exception as exc:
        stage = exc.stage if isinstance(exc, ContractIndexingError) else f"worker_execution:{type(exc).__name__}"[:100]
        logger.exception("indexing_job_attempt_failed", extra={
            "request_id": job["request_id"], "contract_id": job["contract_id"],
            "job_id": job["id"], "worker_id": worker_id, "pid": os.getpid(),
            "stage": stage, "exception_class": type(exc).__name__,
            "retry_attempt": job["attempt_count"],
        })
        async with AsyncSessionLocal() as db:
            await retry_or_fail_indexing_job(
                db, job["id"], job["contract_id"], worker_id,
                job["attempt_count"], job["max_attempts"], stage,
            )
    finally:
        stop_heartbeat.set()
        heartbeat.cancel()
        try:
            await heartbeat
        except asyncio.CancelledError:
            pass
    return True


async def run_worker() -> None:
    configure_logging(os.getenv("LOG_LEVEL", "INFO"))
    await init_db()
    if (settings.ENVIRONMENT.lower() == "production" or os.environ.get("RENDER")) and "sqlite" in db_session.db_url:
        raise RuntimeError("Production indexing worker requires the same shared PostgreSQL DATABASE_URL as the API")
    hostname = socket.gethostname()
    pid = os.getpid()
    worker_id = f"{hostname}:{pid}:{uuid.uuid4()}"
    logger.info("indexing_worker_started", extra={
        "stage": "worker_start", "worker_id": worker_id, "pid": pid, "hostname": hostname,
    })
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    stop_requested = asyncio.Event()

    def _on_shutdown_signal(sig_name: str) -> None:
        if stop_requested.is_set():
            return
        logger.info("indexing_worker_shutdown_signal", extra={
            "stage": "worker_shutdown", "worker_id": worker_id, "pid": pid,
            "safe_error_message": f"Received {sig_name}",
        })
        stop_requested.set()
        if main_task and not main_task.done():
            main_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_shutdown_signal, sig.name)
        except (NotImplementedError, RuntimeError):
            pass

    last_maintenance = 0.0
    maintenance_interval = max(10.0, float(settings.INDEXING_MAINTENANCE_INTERVAL_SECONDS))
    try:
        while not stop_requested.is_set():
            try:
                now_mono = time.monotonic()
                if now_mono - last_maintenance >= maintenance_interval:
                    async with AsyncSessionLocal() as db:
                        recovered = await recover_orphaned_uploads(
                            db, older_than_seconds=settings.INDEXING_ORPHAN_RECOVERY_SECONDS
                        )
                        if recovered:
                            logger.warning("orphaned_contracts_requeued", extra={
                                "stage": "orphan_recovery", "item_count": recovered,
                                "worker_id": worker_id, "pid": pid,
                            })
                        removed_files = await cleanup_abandoned_temp_files(
                            db, older_than_seconds=settings.INDEXING_ORPHAN_RECOVERY_SECONDS
                        )
                        if removed_files:
                            logger.info("abandoned_temp_files_cleaned", extra={
                                "stage": "temp_file_cleanup", "item_count": removed_files,
                                "worker_id": worker_id, "pid": pid,
                            })
                    last_maintenance = now_mono
                processed = await process_next_indexing_job(worker_id)
                if not processed:
                    await asyncio.sleep(max(0.25, settings.INDEXING_WORKER_POLL_SECONDS))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("indexing_worker_iteration_failed", extra={
                    "stage": "worker_loop", "exception_class": type(exc).__name__,
                })
                await asyncio.sleep(max(1.0, settings.INDEXING_WORKER_POLL_SECONDS))
    except asyncio.CancelledError:
        logger.info("indexing_worker_stopped", extra={"stage": "worker_shutdown"})
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        try:
            await db_session.engine.dispose()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(run_worker())
