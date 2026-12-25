from __future__ import annotations

from io import BytesIO
import json
import logging
import os

from cloudinary.exceptions import NotAllowed
from fastapi import HTTPException
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import UploadFile
from starlette.requests import Request

from app.api.v1 import contracts as contracts_api
from app.core.config import settings
from app.core.observability import JsonFormatter
from app.db.models import Base, Contract, IndexingJob
from app.services.ingestion.indexing_jobs import enqueue_indexing_job
from app.services.storage.cloudinary_service import (
    CloudinaryService,
    _sanitize_cloudinary_error,
)
from scripts.start_render_service import _child_env


class _StageCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "performance" and getattr(record, "stage", None) == "upload_cloudinary":
            self.records.append(record)


async def _factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'upload_inv.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def _guest_user(*_args, **_kwargs):
    return None


def _upload_req(req_id: str) -> Request:
    return Request({
        "type": "http", "method": "POST", "path": "/api/v1/contracts/upload",
        "headers": [(b"x-guest-session-id", f"gst-{req_id}".encode("ascii"))],
        "query_string": b"", "server": ("test", 80), "scheme": "http",
        "state": {"request_id": req_id},
    })


def test_sanitize_cloudinary_error_preserves_http_code_and_redacts_secrets():
    exc = NotAllowed(
        "Error 403 - [prodenv:abc] Request forbidden api_key=123456 api_secret=topsecret "
        "signature=deadbeef https://api.cloudinary.com/v1_1/demo/raw/upload?token=xyz"
    )
    info = _sanitize_cloudinary_error(exc)
    assert info["exception_class"] == "NotAllowed"
    assert info["status_code"] == 403
    msg = info["safe_error_message"]
    assert "123456" not in msg
    assert "topsecret" not in msg
    assert "deadbeef" not in msg
    assert "token=xyz" not in msg
    assert "[redacted-url]" in msg


@pytest.mark.asyncio
async def test_upload_cloudinary_stage_reports_error_on_not_allowed(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(contracts_api, "get_current_user_optional", _guest_user)

    svc = CloudinaryService()
    svc._is_initialized = True
    monkeypatch.setattr(contracts_api, "cloudinary_service", svc)

    def raise_not_allowed(*_args, **_kwargs):
        raise NotAllowed("Error 403 - [prodenv:test] Request forbidden due to missing permissions")

    import cloudinary.uploader
    monkeypatch.setattr(cloudinary.uploader, "upload", raise_not_allowed)

    perf_logger = logging.getLogger("performance")
    prev_level = perf_logger.level
    perf_logger.setLevel(logging.INFO)
    capture = _StageCapture()
    perf_logger.addHandler(capture)
    try:
        async with factory() as db:
            contract = await contracts_api.upload_contract(
                _upload_req("req-cld-err"),
                UploadFile(filename="sample.pdf", file=BytesIO(b"%PDF-1.7\nlegal text")),
                None,
                db,
            )
            assert contract.cloudinary_url is None
            assert contract.status == "PROCESSING"
    finally:
        perf_logger.removeHandler(capture)
        perf_logger.setLevel(prev_level)
        await engine.dispose()

    assert len(capture.records) == 1
    rec = capture.records[0]
    assert rec.outcome == "error"
    assert rec.exception_class == "NotAllowed"
    assert rec.status_code == 403
    assert "missing permissions" in rec.safe_error_message


@pytest.mark.asyncio
async def test_upload_cloudinary_stage_reports_skipped_and_ok_accurately(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setattr(contracts_api, "get_current_user_optional", _guest_user)

    # 1. Unconfigured -> skipped (never ok)
    svc_off = CloudinaryService()
    monkeypatch.setattr(settings, "CLOUDINARY_CLOUD_NAME", "")
    monkeypatch.setattr(settings, "CLOUDINARY_API_KEY", "")
    monkeypatch.setattr(settings, "CLOUDINARY_API_SECRET", "")
    monkeypatch.setattr(contracts_api, "cloudinary_service", svc_off)

    perf_logger = logging.getLogger("performance")
    prev_level = perf_logger.level
    perf_logger.setLevel(logging.INFO)
    capture = _StageCapture()
    perf_logger.addHandler(capture)
    try:
        async with factory() as db:
            await contracts_api.upload_contract(
                _upload_req("req-cld-skip"),
                UploadFile(filename="skip.pdf", file=BytesIO(b"%PDF-1.7\nskip")),
                None,
                db,
            )

        # 2. Successful upload -> ok
        svc_ok = CloudinaryService()
        svc_ok._is_initialized = True
        monkeypatch.setattr(contracts_api, "cloudinary_service", svc_ok)

        import cloudinary.uploader
        monkeypatch.setattr(
            cloudinary.uploader,
            "upload",
            lambda *_a, **_kw: {"secure_url": "https://res.cloudinary.com/demo/raw/upload/a.pdf", "public_id": "a"},
        )
        async with factory() as db:
            uploaded = await contracts_api.upload_contract(
                _upload_req("req-cld-ok"),
                UploadFile(filename="ok.pdf", file=BytesIO(b"%PDF-1.7\nok")),
                None,
                db,
            )
            assert uploaded.cloudinary_url == "https://res.cloudinary.com/demo/raw/upload/a.pdf"
    finally:
        perf_logger.removeHandler(capture)
        perf_logger.setLevel(prev_level)
        await engine.dispose()

    assert [r.outcome for r in capture.records] == ["skipped", "ok"]


@pytest.mark.asyncio
async def test_production_upload_fails_safely_without_durable_storage_and_removes_file(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(settings, "INDEXING_SHARED_UPLOADS", False)
    monkeypatch.setenv("RENDER", "1")
    monkeypatch.setattr(contracts_api, "get_current_user_optional", _guest_user)

    svc = CloudinaryService()
    svc._is_initialized = True
    monkeypatch.setattr(contracts_api, "cloudinary_service", svc)

    import cloudinary.uploader
    monkeypatch.setattr(
        cloudinary.uploader,
        "upload",
        lambda *_a, **_kw: (_ for _ in ()).throw(NotAllowed("Error 403 - forbidden")),
    )

    async with factory() as db:
        with pytest.raises(HTTPException) as exc:
            await contracts_api.upload_contract(
                _upload_req("req-prod-503"),
                UploadFile(filename="prod.pdf", file=BytesIO(b"%PDF-1.7\nprod")),
                None,
                db,
            )
        assert exc.value.status_code == 503
        assert await db.scalar(select(func.count()).select_from(IndexingJob)) == 0
        contract = (await db.execute(select(Contract))).scalars().first()
        assert contract is not None
        assert contract.status == "FAILED"
        assert "Durable source storage" in (contract.error_message or "")

    assert list(upload_dir.iterdir()) == []
    await engine.dispose()


@pytest.mark.asyncio
async def test_production_upload_allows_explicit_shared_volume_flag(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(upload_dir))
    monkeypatch.setattr(settings, "INDEXING_SHARED_UPLOADS", True)
    monkeypatch.setenv("RENDER", "1")
    monkeypatch.setattr(contracts_api, "get_current_user_optional", _guest_user)

    svc_off = CloudinaryService()
    monkeypatch.setattr(contracts_api, "cloudinary_service", svc_off)

    async with factory() as db:
        res = await contracts_api.upload_contract(
            _upload_req("req-prod-vol"),
            UploadFile(filename="vol.pdf", file=BytesIO(b"%PDF-1.7\nvol")),
            None,
            db,
        )
        assert res.status == "PROCESSING"
        assert res.indexing_job_id
        assert await db.scalar(select(func.count()).select_from(IndexingJob)) == 1
    await engine.dispose()


def test_supervisor_does_not_default_ephemeral_shared_uploads():
    env = _child_env({"PATH": os.environ.get("PATH", "")})
    assert "INDEXING_SHARED_UPLOADS" not in env
    env_explicit = _child_env({"INDEXING_SHARED_UPLOADS": "true"})
    assert env_explicit["INDEXING_SHARED_UPLOADS"] == "true"


@pytest.mark.asyncio
async def test_enqueue_indexing_job_new_contract_fast_path_and_duplicate_safety(tmp_path):
    engine, factory = await _factory(tmp_path)
    async with factory() as db:
        c = Contract(
            id="c-fast-job", filename="f.pdf", file_path="/tmp/f.pdf",
            file_hash="a" * 64, file_size_bytes=10, status="UPLOADING",
        )
        db.add(c)
        await db.commit()

        job1 = await enqueue_indexing_job(db, c, "req-1", is_new_contract=True)
        await db.commit()
        # Even if caller mistakenly passes is_new_contract=True again, IntegrityError deduplicates cleanly.
        job2 = await enqueue_indexing_job(db, c, "req-2", is_new_contract=True)
        await db.commit()
        assert job1.id == job2.id
        assert await db.scalar(select(func.count()).select_from(IndexingJob)) == 1
    await engine.dispose()


def test_json_formatter_emits_worker_identity_fields():
    record = logging.LogRecord(
        name="contract_indexing_worker", level=logging.INFO, pathname=__file__,
        lineno=1, msg="indexing_worker_started", args=(), exc_info=None,
    )
    record.worker_id = "host-1:42:uuid"
    record.pid = 42
    record.hostname = "host-1"
    record.job_id = "job-99"
    parsed = json.loads(JsonFormatter().format(record))
    assert parsed["worker_id"] == "host-1:42:uuid"
    assert parsed["pid"] == 42
    assert parsed["hostname"] == "host-1"
    assert parsed["job_id"] == "job-99"


def test_fast_pdf_parser_extracts_pages_and_headings_without_pymupdf4llm(tmp_path, monkeypatch):
    import sys
    import fitz
    from app.services.ingestion.parser import DocumentParser

    pdf_path = tmp_path / "fast.pdf"
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_textbox(
        fitz.Rect(50, 50, 550, 760),
        "Section 1. Limitation of Liability\nAggregate liability shall not exceed twelve months of fees.",
        fontsize=11,
    )
    p2 = doc.new_page()
    p2.insert_textbox(
        fitz.Rect(50, 50, 550, 760),
        "ARTICLE 2 Termination\nEither party may terminate with 30 days prior written notice.",
        fontsize=11,
    )
    doc.save(str(pdf_path))
    doc.close()

    monkeypatch.setattr(settings, "PDF_PARSER_MODE", "fast")
    monkeypatch.setitem(sys.modules, "pymupdf4llm", None)

    parsed = DocumentParser.parse_pdf(str(pdf_path), "req-fast-parse")
    assert parsed["total_pages"] == 2
    assert "Limitation of Liability" in parsed["pages"][0]["content"]
    assert any("Section 1" in h for h in parsed["pages"][0]["headings"])
    assert any("ARTICLE 2" in h for h in parsed["pages"][1]["headings"])
