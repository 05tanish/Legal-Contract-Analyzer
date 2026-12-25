from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1 import audit as audit_api
from app.db.models import AuditReport, Base, Contract


async def _factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'audit-leases.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


def _contract():
    return Contract(
        id="leased-contract", filename="contract.pdf", file_path="/tmp/contract.pdf",
        file_hash="d" * 64, file_size_bytes=20, total_pages=1, status="READY",
    )


@pytest.mark.asyncio
async def test_audit_lease_commits_before_graph_and_releases_after_completion(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    monkeypatch.setattr(audit_api, "AsyncSessionLocal", factory)
    async with factory() as db:
        db.add(_contract())
        await db.commit()
        async with audit_api._audit_execution_guard("leased-contract", db) as owner:
            assert owner
            assert not db.in_transaction()
            leased = await db.get(Contract, "leased-contract")
            assert leased.audit_lease_owner == owner
            assert leased.audit_lease_expires_at > datetime.utcnow()
    async with factory() as db:
        released = await db.get(Contract, "leased-contract")
        assert released.audit_lease_owner is None
        assert released.audit_lease_expires_at is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_audit_lease_rejects_other_owner_and_recovers_after_expiry(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    monkeypatch.setattr(audit_api, "AsyncSessionLocal", factory)
    audit_api._contract_audit_locks.clear()
    async with factory() as db:
        contract = _contract()
        contract.audit_lease_owner = "active-owner"
        contract.audit_lease_expires_at = datetime.utcnow() + timedelta(seconds=60)
        db.add(contract)
        await db.commit()
    async with factory() as db:
        with pytest.raises(HTTPException) as error:
            async with audit_api._audit_execution_guard("leased-contract", db):
                pass
        assert error.value.status_code == 409

    async with factory() as db:
        await db.execute(update(Contract).where(Contract.id == "leased-contract").values(
            audit_lease_expires_at=datetime.utcnow() - timedelta(seconds=1)
        ))
        await db.commit()
        async with audit_api._audit_execution_guard("leased-contract", db) as owner:
            assert owner != "active-owner"
    await engine.dispose()


@pytest.mark.asyncio
async def test_stale_audit_owner_cannot_persist_report(tmp_path):
    engine, factory = await _factory(tmp_path)
    async with factory() as db:
        contract = _contract()
        contract.audit_lease_owner = "new-owner"
        contract.audit_lease_expires_at = datetime.utcnow() + timedelta(seconds=60)
        db.add(contract)
        await db.commit()
        with pytest.raises(HTTPException) as error:
            await audit_api._persist_audit_result(
                contract.id, "stale-audit", {
                    "overall_risk_score": 0.0, "risk_level": "LOW",
                    "executive_summary": "", "review_complete": True,
                }, 0.0, "request", db, lease_owner="old-owner",
            )
        assert error.value.status_code == 409
        count = await db.scalar(select(func.count()).select_from(AuditReport))
        assert count == 0
    await engine.dispose()
