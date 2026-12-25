from __future__ import annotations

from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.datastructures import UploadFile

from app.api.v1 import contracts as contracts_api
from app.core.config import settings
from app.db.models import Base, Contract, ContractChunk, IndexingJob
from app.services.ingestion.indexing_jobs import (
    claim_next_indexing_job,
    complete_indexing_job_in_transaction,
    enqueue_indexing_job,
    recover_orphaned_uploads,
    renew_indexing_lease,
    retry_or_fail_indexing_job,
)
from workers import indexing_worker


async def _factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'jobs.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@pytest.mark.asyncio
async def test_upload_persists_contract_and_job_without_running_indexing(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setattr(contracts_api, "get_current_user_optional", _guest_user)
    monkeypatch.setattr(contracts_api.cloudinary_service, "upload_document", _cloudinary_off)
    request = Request({
        "type": "http", "method": "POST", "path": "/upload",
        "headers": [(b"x-guest-session-id", b"guest-session-a")],
        "query_string": b"", "server": ("test", 80), "scheme": "http",
        "state": {"request_id": "upload-request"},
    })
    upload = UploadFile(filename="contract.pdf", file=BytesIO(b"%PDF-1.7\nsynthetic legal text"))
    async with factory() as db:
        response = await contracts_api.upload_contract(request, upload, None, db)
        assert response.status == "PROCESSING"
        assert response.indexing_job_id
        persisted_contract = await db.get(Contract, response.id)
        job_result = await db.execute(select(IndexingJob).where(IndexingJob.contract_id == response.id))
        assert persisted_contract.status == "PROCESSING"
        assert job_result.scalars().first().id == response.indexing_job_id
    await engine.dispose()


async def _guest_user(*_args, **_kwargs):
    return None


async def _cloudinary_off(*_args, **_kwargs):
    return None


@pytest.mark.asyncio
async def test_duplicate_enqueue_returns_one_durable_job(tmp_path):
    engine, factory = await _factory(tmp_path)
    async with factory() as db:
        contract = Contract(
            id="contract-dedup", filename="contract.pdf", file_path="/tmp/contract.pdf",
            file_hash="a" * 64, file_size_bytes=20, status="UPLOADING",
        )
        db.add(contract)
        await db.commit()
        first = await enqueue_indexing_job(db, contract, "request-one")
        await db.commit()
        second = await enqueue_indexing_job(db, contract, "request-two")
        await db.commit()
        assert first.id == second.id
        count = await db.scalar(select(IndexingJob).where(IndexingJob.contract_id == contract.id))
        assert count is not None
    await engine.dispose()


@pytest.mark.asyncio
async def test_job_claim_is_exclusive_renewable_and_recovers_expired_worker(tmp_path):
    engine, factory = await _factory(tmp_path)
    async with factory() as db:
        contract = Contract(
            id="contract-lease", filename="contract.pdf", file_path="/tmp/contract.pdf",
            file_hash="b" * 64, file_size_bytes=20, status="PROCESSING",
        )
        job = IndexingJob(id="job-lease", contract_id=contract.id, status="PENDING",
                          available_at=datetime.utcnow(), max_attempts=4)
        db.add_all([contract, job])
        await db.commit()

        claimed = await claim_next_indexing_job(db, "worker-a", lease_seconds=30)
        assert claimed and claimed["lease_owner"] == "worker-a" and claimed["attempt_count"] == 1
        assert await claim_next_indexing_job(db, "worker-b", lease_seconds=30) is None
        assert await renew_indexing_lease(db, job.id, "worker-a", lease_seconds=30)

        job.lease_expires_at = datetime.utcnow() - timedelta(seconds=1)
        await db.commit()
        recovered = await claim_next_indexing_job(db, "worker-b", lease_seconds=30)
        assert recovered and recovered["lease_owner"] == "worker-b" and recovered["attempt_count"] == 2
    await engine.dispose()


@pytest.mark.asyncio
async def test_worker_completes_job_and_contract_ready_in_same_indexing_transaction(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    monkeypatch.setattr(indexing_worker, "AsyncSessionLocal", factory)
    monkeypatch.setattr(settings, "EMBEDDING_PROVIDER", "bm25")

    async def parse_file(_contract, _request_id):
        return {"total_pages": 1, "pages": [{"page_number": 1, "content": "Liability is limited to the fees paid."}]}

    monkeypatch.setattr(contracts_api, "_parse_contract_file", parse_file)
    async with factory() as db:
        contract = Contract(
            id="contract-worker", filename="contract.pdf", file_path="/tmp/contract.pdf",
            file_hash="c" * 64, file_size_bytes=20, status="PROCESSING",
        )
        job = IndexingJob(id="job-worker", contract_id=contract.id, status="PENDING",
                          available_at=datetime.utcnow(), max_attempts=3)
        db.add_all([contract, job])
        await db.commit()

    assert await indexing_worker.process_next_indexing_job("worker-test")
    async with factory() as db:
        contract = await db.get(Contract, "contract-worker")
        job = await db.get(IndexingJob, "job-worker")
        chunks = await db.scalar(select(ContractChunk).where(ContractChunk.contract_id == contract.id))
        assert contract.status == "READY"
        assert job.status == "COMPLETED"
        assert chunks is not None
    await engine.dispose()


@pytest.mark.asyncio
async def test_retry_backoff_is_bounded_and_stale_worker_cannot_complete(tmp_path):
    engine, factory = await _factory(tmp_path)
    async with factory() as db:
        contract = Contract(
            id="contract-retry", filename="contract.pdf", file_path="/tmp/contract.pdf",
            file_hash="e" * 64, file_size_bytes=20, status="INDEXING",
        )
        job = IndexingJob(id="job-retry", contract_id=contract.id, status="RUNNING",
                          attempt_count=1, max_attempts=2, lease_owner="worker-old",
                          lease_expires_at=datetime.utcnow() + timedelta(seconds=60))
        db.add_all([contract, job])
        await db.commit()

        assert not await complete_indexing_job_in_transaction(db, job.id, "worker-stale")
        assert await retry_or_fail_indexing_job(
            db, job.id, contract.id, "worker-old", 1, 2, "embedding_generation"
        )
        await db.refresh(job)
        await db.refresh(contract)
        assert job.status == "RETRY_WAIT"
        assert job.last_error == "embedding_generation"
        assert job.available_at > datetime.utcnow()
        assert contract.status == "PROCESSING"

        job.available_at = datetime.utcnow() - timedelta(seconds=1)
        await db.commit()
        claimed = await claim_next_indexing_job(db, "worker-new", lease_seconds=30)
        assert claimed and claimed["attempt_count"] == 2
        assert await retry_or_fail_indexing_job(
            db, job.id, contract.id, "worker-new", 2, 2, "qdrant_upsert"
        )
        await db.refresh(job)
        await db.refresh(contract)
        assert job.status == "FAILED"
        assert job.lease_owner is None
        assert contract.status == "FAILED"
    await engine.dispose()


@pytest.mark.asyncio
async def test_orphaned_upload_is_requeued_after_process_interruption(tmp_path):
    engine, factory = await _factory(tmp_path)
    async with factory() as db:
        contract = Contract(
            id="contract-orphan", filename="contract.pdf", file_path="/tmp/contract.pdf",
            file_hash="f" * 64, file_size_bytes=20, status="UPLOADING",
            created_at=datetime.utcnow() - timedelta(minutes=10),
        )
        db.add(contract)
        await db.commit()
        recovered = await recover_orphaned_uploads(db, older_than_seconds=60)
        assert recovered == 1
        job = await db.scalar(select(IndexingJob).where(IndexingJob.contract_id == contract.id))
        assert job and job.status == "PENDING"
        assert contract.status == "PROCESSING"
    await engine.dispose()
