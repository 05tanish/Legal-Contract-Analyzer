from fastapi import APIRouter, UploadFile, File, HTTPException, Depends, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, delete, func
from typing import List, Optional
from datetime import datetime, timedelta
import os
import re
import uuid
import hashlib
import logging
import aiofiles
import asyncio
import contextvars
from contextlib import suppress

from app.core.config import settings
from app.db.session import get_db
from app.db.models import Contract, ContractChunk, User
from app.schemas.contract import ContractResponse, ContractDetailResponse
from app.core.security import (
    security,
    get_current_user_optional,
    get_client_guest_session_id,
    get_user_from_request_or_query,
    validate_contract_access
)
from app.services.ingestion.parser import DocumentParser
from app.services.ingestion.chunker import HierarchicalChunker
from app.services.embedding.embedder import (
    embedding_service,
    EmbeddingProviderError,
    configured_embedding_space,
)
from app.services.vector_store.qdrant_client import qdrant_service, QdrantIndexingError
from app.services.storage.cloudinary_service import cloudinary_service
from app.services.ingestion.indexing_jobs import complete_indexing_job_in_transaction, enqueue_indexing_job
from app.services.clause_detection.detector import clause_detector
from app.services.security.pdf_scanner import scan_pdf_file, scan_pdf_structural_async
from app.core.observability import profile_stage

logger = logging.getLogger(__name__)

# High-performance in-memory metadata cache to eliminate Neon DB query delays on static PDF streaming
_contract_cache: dict = {}
_indexing_claim_lock = asyncio.Lock()
_current_indexing_context: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "current_indexing_context", default={}
)

router = APIRouter()


class ContractIndexingError(RuntimeError):
    def __init__(self, stage: str, safe_message: str):
        super().__init__(safe_message)
        self.stage = stage


class StaleIndexingLease(ContractIndexingError):
    """Worker no longer owns the durable job and must not publish READY."""


def _chunk_data_from_rows(rows: list[ContractChunk], contract_id: str) -> list[dict]:
    result = []
    for row in rows:
        item = {
            "id": row.id,
            "contract_id": contract_id,
            "chunk_index": row.chunk_index,
            "page_number": row.page_number,
            "section_title": row.section_title,
            "content": row.content,
            "parent_id": row.parent_id,
            "is_parent": bool(row.is_parent),
            "metadata": row.metadata_json or {},
        }
        if not row.is_parent:
            prefix = f"[Page {row.page_number}" + (f" | {row.section_title}" if row.section_title else "") + "]: "
            item["search_content"] = prefix + row.content
        result.append(item)
    return result


async def _parse_contract_file(contract: Contract, request_id: str) -> dict:
    file_path = contract.file_path
    downloaded_temp_path = ""
    stage_meta = dict(_current_indexing_context.get())
    with profile_stage("pdf_retrieval", request_id, contract_id=contract.id, **stage_meta) as retrieval_stage:
        if os.path.exists(file_path):
            retrieval_stage["provider"] = "local"
        else:
            candidates = [
                os.path.join(settings.UPLOAD_DIR, os.path.basename(file_path)),
                os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../uploads", os.path.basename(file_path))),
                os.path.abspath(os.path.join(os.path.dirname(__file__), "../../uploads", os.path.basename(file_path))),
            ]
            file_path = next((candidate for candidate in candidates if os.path.exists(candidate)), "")
            if file_path:
                retrieval_stage["provider"] = "local"
            elif contract.cloudinary_url:
                retrieval_stage["provider"] = "cloudinary"
                os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
                temp_path = os.path.join(settings.UPLOAD_DIR, f"{contract.id}_{uuid.uuid4().hex}_{os.path.basename(contract.filename)}")
                downloaded = await cloudinary_service.download_file(contract.cloudinary_url, temp_path)
                if downloaded and os.path.exists(temp_path):
                    file_path = temp_path
                    downloaded_temp_path = temp_path
        if not file_path:
            retrieval_stage["outcome"] = "error"
            retrieval_stage["error_class"] = "FileNotFoundError"
            raise ContractIndexingError("file_read", "Stored PDF could not be retrieved")
    try:
        scan_result = await scan_pdf_structural_async(file_path, request_id=request_id, contract_id=contract.id)
        if scan_result.status in ("blocked", "error"):
            raise ContractIndexingError("pdf_malware_scan", scan_result.public_message)
        with profile_stage("pdf_parsing", request_id, contract_id=contract.id, **stage_meta) as parse_stage:
            parsed = await asyncio.to_thread(DocumentParser.parse_pdf, file_path, request_id, compute_hash=False)
            parse_stage["item_count"] = parsed.get("total_pages", 0)
        if parsed["total_pages"] == 0 or not any(page.get("content", "").strip() for page in parsed["pages"]):
            raise ContractIndexingError("pdf_parsing", "No selectable text was found in the stored PDF")
        return parsed
    except ContractIndexingError:
        raise
    except Exception as exc:
        raise ContractIndexingError("pdf_parsing", "Stored PDF could not be parsed") from exc
    finally:
        if downloaded_temp_path:
            with suppress(OSError):
                os.remove(downloaded_temp_path)


async def _index_contract(
    contract: Contract,
    db: AsyncSession,
    request_id: str,
    parsed_doc: Optional[dict] = None,
    force_rechunk: bool = False,
    indexing_job_id: Optional[str] = None,
    indexing_lease_owner: Optional[str] = None,
) -> Contract:
    """Idempotently index stable chunk IDs, verify Qdrant, then commit DB chunks/READY."""
    stage = "chunking"
    contract_id = contract.id
    stage_meta = {
        k: v
        for k, v in (("job_id", indexing_job_id), ("worker_id", indexing_lease_owner))
        if v
    }
    try:
        existing_res = await db.execute(
            select(ContractChunk)
            .where(ContractChunk.contract_id == contract_id)
            .order_by(ContractChunk.chunk_index.asc())
        )
        existing_rows = existing_res.scalars().all()
        if existing_rows and not force_rechunk:
            chunks_data = _chunk_data_from_rows(existing_rows, contract_id)
        else:
            if parsed_doc is None:
                stage = "pdf_parsing"
                ctx_token = _current_indexing_context.set(stage_meta)
                try:
                    parsed_doc = await _parse_contract_file(contract, request_id)
                finally:
                    _current_indexing_context.reset(ctx_token)
            stage = "chunking"
            with profile_stage("chunking", request_id, contract_id=contract.id, **stage_meta) as chunk_stage:
                chunks_data = await asyncio.to_thread(
                    HierarchicalChunker().chunk_document,
                    contract_id=contract.id,
                    pages=parsed_doc["pages"],
                )
                chunk_stage["item_count"] = len(chunks_data)
            contract.total_pages = parsed_doc["total_pages"]

        children = [chunk for chunk in chunks_data if not chunk.get("is_parent", False)]
        if not children:
            raise ContractIndexingError("chunking", "No searchable text chunks were produced")

        contract.status = "INDEXING"
        contract.error_message = None
        await db.commit()

        points = []
        if embedding_service.dense_enabled:
            qdrant_service.assert_embedding_fingerprint(qdrant_service.contract_collection)
            stage = "embedding_generation"
            search_texts = [chunk.get("search_content", chunk["content"]) for chunk in children]
            with profile_stage(
                "embedding_generation", request_id, contract_id=contract_id,
                provider=configured_embedding_space()["provider"],
                item_count=len(search_texts), batch_size=settings.EMBEDDING_BATCH_SIZE,
                **stage_meta,
            ):
                embeddings = await embedding_service.get_batch_embeddings(search_texts, request_id=request_id)
            if len(embeddings) != len(children):
                raise ContractIndexingError("embedding_generation", "Embedding provider returned an incomplete batch")
            for chunk, vector in zip(children, embeddings):
                if len(vector) != settings.EMBEDDING_DIMENSIONS:
                    raise ContractIndexingError("embedding_generation", "Embedding provider returned an incompatible vector dimension")
                point = chunk.copy()
                point["vector"] = vector
                points.append(point)

            stage = "qdrant_upsert"
            with profile_stage(
                "qdrant_upsert", request_id, contract_id=contract.id,
                provider="qdrant", item_count=len(points),
                batch_size=settings.QDRANT_UPSERT_BATCH_SIZE, **stage_meta,
            ):
                indexed_count = await asyncio.to_thread(qdrant_service.upsert_chunks, points, request_id)
            if indexed_count != len(points):
                raise ContractIndexingError("qdrant_upsert", f"Qdrant verified {indexed_count} of {len(points)} points")
            stage = "qdrant_reconciliation"
            with profile_stage(
                "qdrant_reconciliation", request_id, contract_id=contract.id,
                provider="qdrant", item_count=len(points), **stage_meta,
            ):
                reconciled_count = await asyncio.to_thread(
                    qdrant_service.reconcile_contract_points,
                    contract.id,
                    {str(point["id"]) for point in points},
                    request_id,
                    verified_keep_ids=True,
                )
            if reconciled_count != len(points):
                raise ContractIndexingError(
                    "qdrant_index_verification", f"Qdrant retained {reconciled_count} of {len(points)} expected points"
                )
        else:
            logger.info("contract_indexing_bm25_only", extra={
                "request_id": request_id, "contract_id": contract.id, "stage": "sparse_indexing",
                "item_count": len(children), "provider": "bm25", **stage_meta,
            })

        stage = "postgres_persistence"
        with profile_stage(
            "postgres_chunk_persistence", request_id, contract_id=contract.id,
            item_count=len(chunks_data), **stage_meta,
        ):
            if force_rechunk and existing_rows:
                await db.execute(delete(ContractChunk).where(ContractChunk.contract_id == contract.id))
            if not existing_rows or force_rechunk:
                db.add_all([
                    ContractChunk(
                        id=chunk["id"], contract_id=contract.id, chunk_index=chunk["chunk_index"],
                        page_number=chunk["page_number"], section_title=chunk.get("section_title"),
                        content=chunk["content"], parent_id=chunk.get("parent_id"),
                        is_parent=chunk.get("is_parent", False), metadata_json=chunk.get("metadata", {}),
                    )
                    for chunk in chunks_data
                ])
            if indexing_job_id:
                stage = "indexing_lease_validation"
                completed = await complete_indexing_job_in_transaction(
                    db, indexing_job_id, indexing_lease_owner or ""
                )
                if not completed:
                    raise StaleIndexingLease(
                        "indexing_lease_validation", "Indexing job lease expired or was claimed by another worker"
                    )
                stage = "postgres_persistence"
            contract.status = "READY"
            contract.error_message = None
            await db.commit()
        return contract
    except Exception as exc:
        if isinstance(exc, ContractIndexingError):
            stage = exc.stage
        with suppress(Exception):
            await db.rollback()
        safe_message = (
            str(exc)
            if isinstance(exc, (ContractIndexingError, EmbeddingProviderError, QdrantIndexingError))
            else f"{stage}: indexing failed ({type(exc).__name__})"
        )
        logger.exception(
            "contract_indexing_failed",
            extra={"request_id": request_id, "contract_id": contract_id, "stage": stage,
                   "exception_class": type(exc).__name__, "error_class": type(exc).__name__,
                   "safe_error_message": safe_message, **stage_meta},
        )
        # Qdrant may already contain verified points. Keep them: stable point IDs
        # make the next retry an overwrite, not a duplicate. PostgreSQL and Qdrant
        # do not share a transaction, so the contract remains non-READY until DB commit.
        # For durable worker runs (indexing_job_id set), retry_or_fail_indexing_job owns
        # the PROCESSING vs terminal FAILED transition so transient retries never flash FAILED.
        if not isinstance(exc, StaleIndexingLease) and not indexing_job_id:
            with suppress(Exception):
                failed = await db.get(Contract, contract_id)
                if failed:
                    failed.status = "FAILED"
                    failed.error_message = f"{stage}: {safe_message}"[:500]
                    await db.commit()
        if isinstance(exc, StaleIndexingLease):
            raise
        raise ContractIndexingError(stage, safe_message) from exc

@router.post("/upload", response_model=ContractResponse)
async def upload_contract(
    request: Request,
    file: UploadFile = File(...),
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    """
    Unified Contract Ingestion Endpoint:
    - If user is authenticated: associates contract with user, permanent retention.
    - If user is guest: assigns temporary session ID and TTL (expires_at).
    - Stores PDF in Cloudinary and chunks in relational DB & Qdrant.
    """
    request_id = getattr(request.state, "request_id", "unknown")
    with profile_stage("upload_validation", request_id):
        if not file.filename or not file.filename.lower().endswith(".pdf"):
            raise HTTPException(
                status_code=400,
                detail="Please select a valid PDF file. Other file types are not currently supported."
            )

    # 1. Determine user identity & session
    current_user: Optional[User] = await get_current_user_optional(auth, db)
    guest_session_id = get_client_guest_session_id(request)
    if not current_user and not guest_session_id:
        guest_session_id = str(uuid.uuid4())

    is_guest_upload = current_user is None
    expires_at = (
        datetime.utcnow() + timedelta(hours=settings.GUEST_CONTRACT_RETENTION_HOURS)
        if is_guest_upload else None
    )

    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
    # Sanitize filename to avoid path traversal and special char issues
    safe_filename = re.sub(r'[^a-zA-Z0-9_.\-]', '_', file.filename)
    file_path = os.path.abspath(os.path.join(settings.UPLOAD_DIR, f"{uuid.uuid4()}_{safe_filename}"))

    # Stream to disk in bounded blocks instead of holding the entire upload in RAM.
    bytes_written = 0
    upload_hash = hashlib.sha256()
    pdf_header = bytearray()
    try:
        with profile_stage("upload_file_read_and_store", request_id):
            async with aiofiles.open(file_path, "wb") as buffer:
                while block := await file.read(1024 * 1024):
                    bytes_written += len(block)
                    if bytes_written > settings.MAX_FILE_SIZE_MB * 1024 * 1024:
                        raise HTTPException(status_code=413, detail="The PDF exceeds the maximum upload size.")
                    if len(pdf_header) < 1024:
                        pdf_header.extend(block[:1024 - len(pdf_header)])
                    upload_hash.update(block)
                    await buffer.write(block)
    except BaseException:
        with suppress(OSError):
            os.remove(file_path)
        raise
    if b"%PDF-" not in pdf_header:
        with suppress(OSError):
            os.remove(file_path)
        raise HTTPException(status_code=400, detail="The uploaded file does not contain a valid PDF header.")

    file_digest = upload_hash.hexdigest()

    # Defense-in-depth PDF malware and active-content scan BEFORE deduplication,
    # database persistence, Cloudinary upload, or worker queuing.
    try:
        scan_result = await scan_pdf_file(file_path, request_id=request_id, file_hash=file_digest)
    except BaseException:
        with suppress(OSError):
            os.remove(file_path)
        raise
    if scan_result.status == "blocked":
        with suppress(OSError):
            os.remove(file_path)
        raise HTTPException(status_code=422, detail=scan_result.public_message)
    if scan_result.status == "error":
        with suppress(OSError):
            os.remove(file_path)
        raise HTTPException(status_code=503, detail=scan_result.public_message)
    owner_filter = (
        Contract.user_id == current_user.id
        if current_user
        else and_(Contract.is_guest == True, Contract.guest_session_id == guest_session_id)
    )
    inflight_result = await db.execute(
        select(Contract)
        .where(
            owner_filter,
            Contract.file_hash == file_digest,
            Contract.status.in_(("UPLOADING", "PROCESSING", "INDEXING")),
        )
        .order_by(Contract.created_at.desc())
        .limit(1)
    )
    existing_inflight = inflight_result.scalars().first()
    if existing_inflight:
        with suppress(OSError):
            os.remove(file_path)
        existing_job = await enqueue_indexing_job(db, existing_inflight, request_id)
        await db.commit()
        await db.refresh(existing_inflight)
        response = ContractResponse.model_validate(existing_inflight)
        return response.model_copy(update={"indexing_job_id": existing_job.id})

    now = datetime.utcnow()
    contract = Contract(
        id=str(uuid.uuid4()),
        filename=file.filename,
        file_path=file_path,
        file_hash=file_digest,
        file_size_bytes=bytes_written,
        total_pages=0,
        contract_type="UNCLASSIFIED",
        status="UPLOADING",
        is_guest=is_guest_upload,
        user_id=current_user.id if current_user else None,
        guest_session_id=guest_session_id if is_guest_upload else None,
        expires_at=expires_at,
        created_at=now,
        updated_at=now,
    )
    try:
        with profile_stage("upload_contract_persistence", request_id, contract_id=contract.id):
            db.add(contract)
            await db.commit()
    except Exception:
        with suppress(OSError):
            os.remove(file_path)
        raise

    # Persist the source before queuing. Parsing, embeddings and vector indexing
    # run in the database-backed worker, so the API never reports READY early.
    cloud_info = None
    cloudinary_service.reset_last_upload_error()
    cloudinary_configured = cloudinary_service.is_configured()
    try:
        clean_name = re.sub(r'[^a-zA-Z0-9_.\-]', '_', file.filename)
        public_id = f"{contract.id}_{os.path.splitext(clean_name)[0]}"
        with profile_stage("upload_cloudinary", request_id, contract_id=contract.id) as cloud_stage:
            cloud_info = await cloudinary_service.upload_document(
                file_path=file_path,
                public_id=public_id,
                folder="guest_contracts" if is_guest_upload else "contracts"
            )
            if cloud_info and cloud_info.get("secure_url"):
                cloud_stage["outcome"] = "ok"
            else:
                last_err = cloudinary_service.get_last_upload_error()
                if last_err:
                    cloud_stage["outcome"] = "error"
                    cloud_stage.update(last_err)
                elif not cloudinary_configured:
                    cloud_stage["outcome"] = "skipped"
                    cloud_stage["safe_error_message"] = "Cloudinary is not configured."
                else:
                    cloud_stage["outcome"] = "error"
                    cloud_stage["safe_error_message"] = "Cloudinary upload returned no remote URL."
    except Exception as e:
        logger.warning("cloudinary_source_upload_failed", extra={
            "request_id": request_id, "contract_id": contract.id, "stage": "upload_cloudinary",
            "exception_class": type(e).__name__,
            "safe_error_message": "Cloudinary upload raised an exception.",
        })
    if cloud_info and cloud_info.get("secure_url"):
        contract.cloudinary_url = cloud_info.get("secure_url")
        contract.cloudinary_public_id = cloud_info.get("public_id")
        with profile_stage("upload_cloudinary_metadata_persistence", request_id, contract_id=contract.id):
            await db.commit()
        logger.info("contract_source_stored_remotely", extra={
            "request_id": request_id, "contract_id": contract.id, "stage": "upload_cloudinary",
        })

    production_runtime = settings.ENVIRONMENT.lower() == "production" or bool(os.environ.get("RENDER"))
    if production_runtime and not contract.cloudinary_url and not settings.INDEXING_SHARED_UPLOADS:
        with suppress(OSError):
            os.remove(file_path)
        contract.status = "FAILED"
        contract.error_message = (
            "Durable source storage is unavailable; configure Cloudinary upload permissions "
            "or a real persistent shared upload volume."
        )
        await db.commit()
        raise HTTPException(
            status_code=503,
            detail="Upload was saved, but durable worker storage is not configured. Please contact support.",
            headers={"X-Contract-ID": contract.id},
        )

    with profile_stage("indexing_job_persistence", request_id, contract_id=contract.id):
        job = await enqueue_indexing_job(db, contract, request_id, is_new_contract=True)
        await db.commit()

    # Cache metadata for instant PDF streaming
    with profile_stage("upload_response_preparation", request_id):
        _contract_cache[contract.id] = {
            "file_path": file_path,
            "user_id": contract.user_id,
            "is_guest": contract.is_guest,
            "guest_session_id": contract.guest_session_id,
            "expires_at": contract.expires_at,
            "cloudinary_url": contract.cloudinary_url,
            "filename": contract.filename
        }
        response = ContractResponse.model_validate(contract)
        return response.model_copy(update={"indexing_job_id": job.id})


@router.post("/{contract_id}/retry-indexing", response_model=ContractResponse)
async def retry_contract_indexing(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    """Recover a failed upload from its stored PDF, without accepting another file."""
    request_id = getattr(request.state, "request_id", "unknown")
    current_user = await get_current_user_optional(auth, db)
    guest_session_id = get_client_guest_session_id(request)

    async with _indexing_claim_lock:
        result = await db.execute(
            select(Contract).where(Contract.id == contract_id).with_for_update()
        )
        contract = result.scalars().first()
        if not contract:
            raise HTTPException(status_code=404, detail="Contract not found.")
        validate_contract_access(contract, current_user, guest_session_id)

        if contract.status == "READY":
            return contract
        if contract.status == "INDEXING":
            started = contract.updated_at or datetime.utcnow()
            if datetime.utcnow() - started < timedelta(minutes=30):
                raise HTTPException(status_code=409, detail="Indexing is already in progress for this contract.")
        elif contract.status in {"UPLOADING", "PROCESSING"}:
            started = contract.updated_at or datetime.utcnow()
            if datetime.utcnow() - started < timedelta(minutes=30):
                raise HTTPException(status_code=409, detail="Contract processing is already in progress.")

        contract.status = "INDEXING"
        contract.error_message = None
        await db.commit()

    try:
        return await _index_contract(contract, db, request_id)
    except ContractIndexingError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Retry indexing failed during {exc.stage}. The stored document is preserved.",
            headers={"X-Contract-ID": contract.id},
        ) from exc


@router.get("", response_model=List[ContractResponse])
async def list_contracts(
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    """
    Lists contracts strictly scoped to the authenticated user.
    Without sign-in, returns empty list [] to guarantee no history leaks.
    """
    current_user: Optional[User] = await get_current_user_optional(auth, db)
    if not current_user:
        return []

    result = await db.execute(
        select(Contract)
        .where(Contract.user_id == current_user.id)
        .order_by(Contract.created_at.desc())
    )
    return result.scalars().all()

@router.get("/{contract_id}", response_model=ContractDetailResponse)
async def get_contract(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    """Retrieves contract metadata with ownership validation."""
    current_user = await get_user_from_request_or_query(request, db)
    if not current_user and not (request.headers.get("Authorization") or "").startswith("Bearer "):
        current_user = await get_current_user_optional(auth, db)
    guest_session_id = get_client_guest_session_id(request)

    result = await db.execute(select(Contract).where(Contract.id == contract_id))
    contract = result.scalars().first()
    if not contract:
        raise HTTPException(status_code=404, detail="We could not find the requested contract document.")

    # Validate ownership & guest TTL
    validate_contract_access(contract, current_user, guest_session_id)

    # Populate cache for future instant access
    _contract_cache[contract.id] = {
        "file_path": contract.file_path,
        "user_id": contract.user_id,
        "is_guest": contract.is_guest,
        "guest_session_id": contract.guest_session_id,
        "expires_at": contract.expires_at,
        "cloudinary_url": contract.cloudinary_url,
        "filename": contract.filename
    }

    if contract.status in ("UPLOADING", "PROCESSING", "INDEXING"):
        chunks_count = 0
    else:
        chunks_count = await db.scalar(
            select(func.count()).select_from(ContractChunk).where(ContractChunk.contract_id == contract_id)
        ) or 0

    data = ContractDetailResponse.model_validate(contract)
    data.chunks_count = chunks_count
    return data

@router.api_route("/{contract_id}/pdf", methods=["GET", "HEAD"])
async def get_contract_pdf(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    """Streams contract PDF with IDOR protection and in-memory cache for instant loading."""
    current_user = await get_user_from_request_or_query(request, db)
    if not current_user:
        current_user = await get_current_user_optional(auth, db)
    guest_session_id = get_client_guest_session_id(request)

    # 1. Check in-memory cache for near-instant 0ms response
    cached = _contract_cache.get(contract_id)
    if cached:
        from app.db.models import Contract as ContractModel
        fake_contract = ContractModel(
            id=contract_id,
            user_id=cached.get("user_id"),
            is_guest=cached.get("is_guest", False),
            guest_session_id=cached.get("guest_session_id"),
            expires_at=cached.get("expires_at"),
            file_path=cached.get("file_path"),
            cloudinary_url=cached.get("cloudinary_url"),
            filename=cached.get("filename", "contract.pdf")
        )
        validate_contract_access(fake_contract, current_user, guest_session_id)
        cached_file = cached.get("file_path")
        cached_name = cached.get("filename", "contract.pdf")
        cached_cloudinary = cached.get("cloudinary_url")
        if cached_file and os.path.exists(cached_file):
            return FileResponse(
                cached_file,
                media_type="application/pdf",
                filename=cached_name,
                content_disposition_type="inline",
                headers={
                    "Cache-Control": "private, max-age=3600",
                    "Content-Disposition": f'inline; filename="{cached_name}"',
                    "X-Content-Type-Options": "nosniff"
                }
            )
        elif cached_cloudinary:
            # Local file missing (container restart) — redirect to Cloudinary instantly
            return RedirectResponse(url=cached_cloudinary, status_code=302)
        # else fall through to DB query below

    # 2. Query DB if not cached
    result = await db.execute(select(Contract).where(Contract.id == contract_id))
    contract = result.scalars().first()
    if not contract:
        raise HTTPException(status_code=404, detail="We could not find the requested contract document.")

    # Validate access & TTL
    validate_contract_access(contract, current_user, guest_session_id)

    file_path = contract.file_path
    # Try to resolve local file path first
    if not os.path.exists(file_path):
        basename = os.path.basename(file_path)
        candidates = [
            os.path.join(settings.UPLOAD_DIR, basename),
            os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../uploads", basename)),
            os.path.abspath(os.path.join(os.path.dirname(__file__), "../../uploads", basename)),
        ]
        found_local = False
        for cand in candidates:
            if os.path.exists(cand):
                file_path = cand
                found_local = True
                break
        # If file is not on disk, redirect instantly to Cloudinary (no slow download)
        if not found_local:
            if contract.cloudinary_url:
                logger.info(f"Local file missing for {contract.id}, redirecting to Cloudinary")
                return RedirectResponse(url=contract.cloudinary_url, status_code=302)
            else:
                raise HTTPException(status_code=404, detail="The requested document file could not be found. Please re-upload the contract.")

    # Update cache
    _contract_cache[contract.id] = {
        "file_path": file_path,
        "user_id": contract.user_id,
        "is_guest": contract.is_guest,
        "guest_session_id": contract.guest_session_id,
        "expires_at": contract.expires_at,
        "cloudinary_url": contract.cloudinary_url,
        "filename": contract.filename
    }

    return FileResponse(
        file_path,
        media_type="application/pdf",
        filename=contract.filename or "contract.pdf",
        content_disposition_type="inline",
        headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Disposition": f'inline; filename="{contract.filename or "contract.pdf"}"',
            "X-Content-Type-Options": "nosniff"
        }
    )


@router.post("/{contract_id}/detect-clauses")
async def detect_contract_clauses(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    """
    Lightweight Cause / Clause Detection Endpoint:
    Available to BOTH Guest and Authenticated users!
    Uses pre-trained NLP / CUAD model for instantaneous, zero-LLM-cost clause classification.
    """
    current_user = await get_current_user_optional(auth, db)
    guest_session_id = get_client_guest_session_id(request)

    result = await db.execute(select(Contract).where(Contract.id == contract_id))
    contract = result.scalars().first()
    if not contract:
        raise HTTPException(status_code=404, detail="Contract not found.")

    validate_contract_access(contract, current_user, guest_session_id)

    # Fetch chunks
    chunks_res = await db.execute(
        select(ContractChunk)
        .where(ContractChunk.contract_id == contract_id)
        .order_by(ContractChunk.chunk_index.asc())
    )
    chunks = chunks_res.scalars().all()

    chunks_data = [
        {
            "id": c.id,
            "page_number": c.page_number,
            "section_title": c.section_title,
            "content": c.content,
        }
        for c in chunks if not c.is_parent
    ]

    detected = clause_detector.detect_clauses_in_chunks(chunks_data)

    return {
        "contract_id": contract.id,
        "filename": contract.filename,
        "total_clauses_detected": len(detected),
        "is_guest": contract.is_guest,
        "expires_at": contract.expires_at.isoformat() if contract.expires_at else None,
        "clauses": detected
    }

@router.delete("/{contract_id}")
async def delete_contract(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    """
    Deletes contract and permanently removes all resources:
    - Purges Qdrant vector points
    - Purges Cloudinary original asset
    - Purges local file
    - Purges database records (cascading to chunks, reports, findings)
    """
    current_user = await get_current_user_optional(auth, db)
    guest_session_id = get_client_guest_session_id(request)

    result = await db.execute(select(Contract).where(Contract.id == contract_id))
    contract = result.scalars().first()
    if not contract:
        raise HTTPException(status_code=404, detail="Contract not found.")

    validate_contract_access(contract, current_user, guest_session_id)
    if contract.status in {"UPLOADING", "PROCESSING", "INDEXING"}:
        raise HTTPException(
            status_code=409,
            detail="This document is still being indexed. Delete it after indexing reaches a terminal state.",
        )

    # 1. Qdrant vectors deletion
    qdrant_deleted = await asyncio.to_thread(qdrant_service.delete_contract_points, contract_id)

    # 2. Cloudinary deletion
    cloud_deleted = True
    if contract.cloudinary_public_id:
        cloud_deleted = await cloudinary_service.delete_file(
            public_id=contract.cloudinary_public_id,
            resource_type="raw"
        )

    # 3. Local file deletion
    if contract.file_path and os.path.exists(contract.file_path):
        try:
            os.remove(contract.file_path)
        except Exception as e:
            logger.warning(f"Failed to remove local file {contract.file_path}: {e}")

    # 4. Database deletion
    await db.delete(contract)
    await db.commit()

    # 5. Clear from in-memory cache
    _contract_cache.pop(contract_id, None)

    logger.info(f"Contract {contract_id} permanently deleted (Qdrant: {qdrant_deleted}, Cloudinary: {cloud_deleted}).")

    return {
        "success": True,
        "message": "Contract and all associated resources permanently deleted.",
        "contract_id": contract_id
    }

@router.post("/{contract_id}/reindex", response_model=ContractDetailResponse)
async def reindex_contract(
    contract_id: str,
    request: Request,
    auth: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    """Re-parses, re-chunks, re-embeds, and re-indexes an uploaded contract."""
    request_id = getattr(request.state, "request_id", "unknown")
    current_user = await get_current_user_optional(auth, db)
    guest_session_id = get_client_guest_session_id(request)

    async with _indexing_claim_lock:
        result = await db.execute(select(Contract).where(Contract.id == contract_id).with_for_update())
        contract = result.scalars().first()
        if not contract:
            raise HTTPException(status_code=404, detail="The requested contract document was not found.")
        validate_contract_access(contract, current_user, guest_session_id)
        if contract.status == "INDEXING":
            started = contract.updated_at or datetime.utcnow()
            if datetime.utcnow() - started < timedelta(minutes=30):
                raise HTTPException(status_code=409, detail="Indexing is already in progress for this contract.")
        contract.status = "INDEXING"
        contract.error_message = None
        await db.commit()

    try:
        contract = await _index_contract(contract, db, request_id, force_rechunk=True)
    except ContractIndexingError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Reindexing failed during {exc.stage}. The stored contract data was preserved for retry.",
            headers={"X-Contract-ID": contract.id},
        ) from exc

    data = ContractDetailResponse.model_validate(contract)
    data.chunks_count = await db.scalar(
        select(func.count()).select_from(ContractChunk).where(ContractChunk.contract_id == contract_id)
    ) or 0
    return data
