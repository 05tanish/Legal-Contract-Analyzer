from qdrant_client import QdrantClient
from qdrant_client.http import models as qmodels
from app.core.config import settings
from typing import List, Dict, Any, Optional
import logging
import math
import random
import time

import os
import uuid

from app.services.embedding.embedder import configured_embedding_space, embedding_space_fingerprint

logger = logging.getLogger(__name__)


class QdrantIndexingError(RuntimeError):
    """A point batch could not be confirmed in the configured Qdrant collection."""


def _is_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    return isinstance(exc, (TimeoutError, ConnectionError, OSError)) or type(exc).__name__ in {
        "ResponseHandlingException", "ReadTimeout", "ConnectTimeout", "ConnectError", "NetworkError"
    }

class QdrantService:
    @staticmethod
    def _timeout_seconds() -> int:
        # qdrant-client's OpenAPI REST client casts str(timeout) with int(params["timeout"]),
        # so passing a float like 10.0 raises ValueError("invalid literal for int(): '10.0'").
        return max(1, int(round(float(settings.QDRANT_OPERATION_TIMEOUT_SECONDS))))

    def __init__(self):
        self.contract_collection = settings.QDRANT_COLLECTION_NAME
        self.legal_collection = settings.QDRANT_LEGAL_COLLECTION_NAME
        self._embedding_fingerprints: dict[str, str] = {}
        
        is_cloud = bool(
            os.environ.get("RENDER") or os.environ.get("RAILWAY_ENVIRONMENT")
            or os.environ.get("FLY_APP_NAME") or settings.ENVIRONMENT.lower() == "production"
        )
        is_localhost = "localhost" in settings.QDRANT_URL or "127.0.0.1" in settings.QDRANT_URL
        allow_memory = settings.QDRANT_ALLOW_IN_MEMORY_FALLBACK or (
            not is_cloud and settings.ENVIRONMENT.lower() in {"development", "test"}
        )
        self._production = is_cloud

        if is_cloud and is_localhost and not settings.QDRANT_API_KEY:
            raise RuntimeError("Production requires a reachable remote Qdrant URL; local/in-memory Qdrant is disabled")

        try:
            if settings.QDRANT_API_KEY:
                self.client = QdrantClient(
                    url=settings.QDRANT_URL, api_key=settings.QDRANT_API_KEY,
                    timeout=self._timeout_seconds(),
                )
            else:
                self.client = QdrantClient(url=settings.QDRANT_URL, timeout=self._timeout_seconds())
            self.client.get_collections()
            self._ensure_collections_exist()
            logger.info("qdrant_connected", extra={"provider": "qdrant", "contract_id": "startup"})
        except Exception as e:
            if not allow_memory or is_cloud:
                logger.error("qdrant_startup_failed", extra={"exception_class": type(e).__name__})
                raise RuntimeError("Configured Qdrant is unavailable or incompatible; refusing volatile fallback") from e
            logger.warning("qdrant_unavailable_using_local_memory", extra={"exception_class": type(e).__name__})
            self.client = QdrantClient(":memory:")
            self._ensure_collections_exist()

    def _ensure_collections_exist(self):
        try:
            collections = self.client.get_collections().collections
            existing_names = {c.name for c in collections}

            # 1. Contract Collection (Private / Tenant-scoped)
            if self.contract_collection not in existing_names:
                if self._production:
                    raise RuntimeError(f"Required production collection '{self.contract_collection}' is missing")
                self.client.create_collection(
                    collection_name=self.contract_collection,
                    vectors_config=qmodels.VectorParams(
                        size=settings.EMBEDDING_DIMENSIONS,
                        distance=qmodels.Distance.COSINE
                    )
                )
                self.client.create_payload_index(
                    collection_name=self.contract_collection,
                    field_name="contract_id",
                    field_schema=qmodels.PayloadSchemaType.KEYWORD
                )
                self.client.create_payload_index(
                    collection_name=self.contract_collection,
                    field_name="is_parent",
                    field_schema=qmodels.PayloadSchemaType.BOOL
                )
                logger.info(f"Initialized Qdrant collection: {self.contract_collection}")
            self._validate_collection_dimension(self.contract_collection)
            self._validate_embedding_fingerprint(self.contract_collection)

            # 2. Indian Legal Knowledge Corpus (Shared across users)
            if self.legal_collection not in existing_names:
                if self._production:
                    raise RuntimeError(f"Required production collection '{self.legal_collection}' is missing")
                self.client.create_collection(
                    collection_name=self.legal_collection,
                    vectors_config=qmodels.VectorParams(
                        size=settings.EMBEDDING_DIMENSIONS,
                        distance=qmodels.Distance.COSINE
                    )
                )
                self.client.create_payload_index(
                    collection_name=self.legal_collection,
                    field_name="document_type",
                    field_schema=qmodels.PayloadSchemaType.KEYWORD
                )
                self.client.create_payload_index(
                    collection_name=self.legal_collection,
                    field_name="act_name",
                    field_schema=qmodels.PayloadSchemaType.KEYWORD
                )
                self.client.create_payload_index(
                    collection_name=self.legal_collection,
                    field_name="section_number",
                    field_schema=qmodels.PayloadSchemaType.KEYWORD
                )
                logger.info(f"Initialized Qdrant collection: {self.legal_collection}")
            self._validate_collection_dimension(self.legal_collection)
            self._validate_embedding_fingerprint(self.legal_collection)

        except Exception as e:
            logger.error(f"Error checking/creating Qdrant collections: {e}")
            raise

    @staticmethod
    def _fingerprint_point_id(collection_name: str) -> str:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"contractiq:embedding-space:{collection_name}"))

    def _validate_embedding_fingerprint(self, collection_name: str) -> None:
        space = configured_embedding_space()
        if space["provider"] == "bm25":
            return
        expected = embedding_space_fingerprint()
        cached = self._embedding_fingerprints.get(collection_name)
        if cached == expected:
            return

        marker_id = self._fingerprint_point_id(collection_name)
        marker = self.client.retrieve(
            collection_name=collection_name, ids=[marker_id], with_payload=True, with_vectors=False,
            timeout=self._timeout_seconds(),
        )
        if marker:
            payload = marker[0].payload or {}
            actual = payload.get("embedding_fingerprint")
            if actual != expected:
                raise RuntimeError(
                    f"Qdrant collection '{collection_name}' embedding fingerprint mismatch; "
                    "configured model/preprocessing is incompatible and explicit reindexing is required"
                )
            self._embedding_fingerprints[collection_name] = expected
            return

        count = self.client.count(
            collection_name=collection_name, exact=True,
            timeout=self._timeout_seconds(),
        ).count
        acknowledged = settings.QDRANT_EXPECTED_EMBEDDING_FINGERPRINT
        if count and acknowledged != expected:
            # Handle concurrent startup race where another process upserts the marker
            # between our initial retrieve() and count() calls.
            rechecked = self.client.retrieve(
                collection_name=collection_name, ids=[marker_id], with_payload=True, with_vectors=False,
                timeout=self._timeout_seconds(),
            )
            if rechecked:
                actual = (rechecked[0].payload or {}).get("embedding_fingerprint")
                if actual != expected:
                    raise RuntimeError(
                        f"Qdrant collection '{collection_name}' embedding fingerprint mismatch; "
                        "configured model/preprocessing is incompatible and explicit reindexing is required"
                    )
                self._embedding_fingerprints[collection_name] = expected
                return
            raise RuntimeError(
                f"Qdrant collection '{collection_name}' has unmarked existing vectors. "
                "Set QDRANT_EXPECTED_EMBEDDING_FINGERPRINT to the computed configured fingerprint "
                "only after confirming compatibility; otherwise reindex into a planned compatible collection"
            )

        vector = [0.0] * settings.EMBEDDING_DIMENSIONS
        vector[0] = 1.0
        self.client.upsert(
            collection_name=collection_name,
            points=[qmodels.PointStruct(
                id=marker_id,
                vector=vector,
                payload={"contractiq_internal": "embedding_fingerprint", "embedding_fingerprint": expected,
                         "embedding_space": space},
            )],
            wait=True,
            timeout=self._timeout_seconds(),
        )
        confirmed = self.client.retrieve(
            collection_name=collection_name, ids=[marker_id], with_payload=True, with_vectors=False,
            timeout=self._timeout_seconds(),
        )
        if not confirmed or (confirmed[0].payload or {}).get("embedding_fingerprint") != expected:
            raise RuntimeError(f"Could not persist embedding fingerprint for Qdrant collection '{collection_name}'")
        self._embedding_fingerprints[collection_name] = expected
        logger.info("qdrant_embedding_fingerprint_verified", extra={
            "collection": collection_name, "embedding_fingerprint": expected,
            "provider": space["provider"], "model": space["model"],
        })

    def assert_embedding_fingerprint(self, collection_name: str | None = None) -> None:
        self._validate_embedding_fingerprint(collection_name or self.contract_collection)

    def _validate_collection_dimension(self, collection_name: str) -> None:
        collection = self.client.get_collection(collection_name=collection_name)
        vectors = collection.config.params.vectors
        if isinstance(vectors, dict):
            raise RuntimeError(
                f"Collection '{collection_name}' uses named vectors; this application expects one unnamed vector"
            )
        else:
            actual_dimension = getattr(vectors, "size", None)
            actual_distance = str(getattr(vectors, "distance", "")).lower().split(".")[-1]
        if actual_dimension != settings.EMBEDDING_DIMENSIONS:
            raise RuntimeError(
                f"Collection '{collection_name}' dimension {actual_dimension} does not match configured "
                f"dimension {settings.EMBEDDING_DIMENSIONS}; existing data was not modified"
            )
        if actual_distance != "cosine":
            raise RuntimeError(
                f"Collection '{collection_name}' uses {actual_distance or 'unknown'} distance; expected cosine; existing data was not modified"
            )

    # ----------------------------------------------------
    # Private Contract Operations
    # ----------------------------------------------------
    def upsert_chunks(self, points: List[Dict[str, Any]], request_id: str = "unknown") -> int:
        """Idempotently upsert and verify every child point in bounded batches."""
        if not points:
            return 0
        self._validate_embedding_fingerprint(self.contract_collection)
        contract_ids = {p.get("contract_id") for p in points}
        if len(contract_ids) != 1 or None in contract_ids:
            raise ValueError("A Qdrant chunk batch must contain exactly one contract_id")
        point_ids = [str(p.get("id", "")) for p in points]
        if any(not point_id for point_id in point_ids) or len(set(point_ids)) != len(point_ids):
            raise ValueError("Qdrant chunk point IDs must be present and unique")
        for point in points:
            vector = point.get("vector")
            if not isinstance(vector, (list, tuple)) or len(vector) != settings.EMBEDDING_DIMENSIONS:
                raise ValueError("Qdrant point vector has an invalid configured dimension")
            if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in vector):
                raise ValueError("Qdrant point vector contains invalid numeric values")

        qdrant_points = [
            qmodels.PointStruct(
                id=p["id"],
                vector=p["vector"],
                payload={
                    "contract_id": p["contract_id"],
                    "chunk_id": p["id"],
                    "page_number": p["page_number"],
                    "parent_id": p.get("parent_id"),
                    "section_title": p.get("section_title"),
                    "content": p["content"],
                    "is_parent": p.get("is_parent", False)
                }
            )
            for p in points
        ]

        batch_size = max(1, settings.QDRANT_UPSERT_BATCH_SIZE)
        contract_id = next(iter(contract_ids))
        completed_count = 0
        for start in range(0, len(qdrant_points), batch_size):
            batch = qdrant_points[start:start + batch_size]
            batch_ids = [point.id for point in batch]
            for attempt in range(max(0, settings.QDRANT_MAX_RETRIES) + 1):
                stage_start = time.perf_counter()
                try:
                    upsert_start = time.perf_counter()
                    result = self.client.upsert(
                        collection_name=self.contract_collection,
                        points=batch,
                        wait=True,
                        timeout=self._timeout_seconds(),
                    )
                    upsert_ms = round((time.perf_counter() - upsert_start) * 1000, 2)
                    status = getattr(result, "status", None)
                    if status is not None and str(status).lower().split(".")[-1] != "completed":
                        raise QdrantIndexingError("Qdrant did not confirm batch completion")
                    logger.info(
                        "qdrant_batch_upserted",
                        extra={"request_id": request_id, "contract_id": contract_id,
                               "provider": "qdrant", "stage": "qdrant_upsert_batch",
                               "item_count": len(batch), "batch_size": batch_size,
                               "retry_attempt": attempt, "duration_ms": upsert_ms, "outcome": "ok"},
                    )
                    verify_start = time.perf_counter()
                    retrieved = self.client.retrieve(
                        collection_name=self.contract_collection,
                        ids=batch_ids,
                        with_payload=False,
                        with_vectors=False,
                        timeout=self._timeout_seconds(),
                    )
                    verify_ms = round((time.perf_counter() - verify_start) * 1000, 2)
                    retrieved_ids = {str(point.id) for point in retrieved}
                    if retrieved_ids != set(batch_ids):
                        raise QdrantIndexingError(
                            f"Qdrant verification returned {len(retrieved_ids)} of {len(batch_ids)} points"
                        )
                    completed_count += len(batch)
                    logger.info(
                        "qdrant_batch_verified",
                        extra={"request_id": request_id, "contract_id": contract_id,
                               "provider": "qdrant", "stage": "qdrant_index_verification",
                               "item_count": len(batch), "batch_size": batch_size,
                               "retry_attempt": attempt, "duration_ms": verify_ms, "outcome": "ok"},
                    )
                    break
                except Exception as exc:
                    retryable = _is_retryable(exc)
                    logger.warning(
                        "qdrant_batch_failed",
                        extra={"request_id": request_id, "contract_id": contract_id,
                               "provider": "qdrant", "stage": "qdrant_upsert",
                               "item_count": len(batch), "batch_size": batch_size,
                               "retry_attempt": attempt, "duration_ms": round((time.perf_counter() - stage_start) * 1000, 2),
                               "outcome": "error", "exception_class": type(exc).__name__,
                               "error_class": type(exc).__name__,
                               "safe_error_message": f"Qdrant batch failed (retryable={retryable})"},
                    )
                    if not retryable or attempt >= settings.QDRANT_MAX_RETRIES:
                        raise QdrantIndexingError(
                            f"Qdrant indexed {completed_count} of {len(points)} requested points; batch verification failed"
                        ) from exc
                    time.sleep(min(4.0, 0.4 * (2 ** attempt)) + random.uniform(0, 0.2))
        if completed_count != len(points):
            raise QdrantIndexingError(f"Qdrant indexed {completed_count} of {len(points)} requested points")
        return completed_count

    def delete_contract_points(self, contract_id: str) -> bool:
        """
        Deletes all vector points associated with a specific contract_id.
        Used for contract deletion and automated guest cleanup.
        Idempotent: safe to run if points do not exist.
        """
        try:
            query_filter = qmodels.Filter(
                must=[
                    qmodels.FieldCondition(
                        key="contract_id",
                        match=qmodels.MatchValue(value=contract_id)
                    )
                ]
            )
            selector = qmodels.FilterSelector(filter=query_filter)
            self.client.delete(
                collection_name=self.contract_collection,
                points_selector=selector
            )
            logger.info(f"Successfully removed Qdrant points for contract_id={contract_id} from {self.contract_collection}")
            return True
        except Exception as e:
            logger.error(f"Failed to delete points for contract_id={contract_id} in Qdrant: {e}")
            return False

    def reconcile_contract_points(
        self,
        contract_id: str,
        keep_ids: set[str],
        request_id: str = "unknown",
        *,
        verified_keep_ids: bool = False,
    ) -> int:
        """Remove stale points for one contract after all desired points are verified."""
        started = time.perf_counter()
        query_filter = qmodels.Filter(
            must=[qmodels.FieldCondition(key="contract_id", match=qmodels.MatchValue(value=contract_id))]
        )
        # Fast path: when upsert_chunks just confirmed every ID in keep_ids exists,
        # an exact contract count equal to len(keep_ids) proves zero stale points exist.
        if verified_keep_ids and callable(getattr(self.client, "count", None)):
            count_result = self.client.count(
                collection_name=self.contract_collection,
                count_filter=query_filter,
                exact=True,
                timeout=self._timeout_seconds(),
            )
            existing_count = getattr(count_result, "count", None)
            if isinstance(existing_count, int) and existing_count == len(keep_ids):
                logger.info(
                    "qdrant_contract_points_reconciled",
                    extra={
                        "request_id": request_id, "contract_id": contract_id,
                        "provider": "qdrant", "stage": "qdrant_reconciliation",
                        "item_count": len(keep_ids), "stale_point_count": 0,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                        "outcome": "ok",
                    },
                )
                return len(keep_ids)

        stale_ids = []
        offset = None
        while True:
            page, offset = self.client.scroll(
                collection_name=self.contract_collection,
                scroll_filter=query_filter,
                limit=256,
                offset=offset,
                with_payload=False,
                with_vectors=False,
                timeout=self._timeout_seconds(),
            )
            stale_ids.extend(str(point.id) for point in page if str(point.id) not in keep_ids)
            if offset is None:
                break

        for start in range(0, len(stale_ids), max(1, settings.QDRANT_UPSERT_BATCH_SIZE)):
            batch = stale_ids[start:start + max(1, settings.QDRANT_UPSERT_BATCH_SIZE)]
            self.client.delete(
                collection_name=self.contract_collection,
                points_selector=qmodels.PointIdsList(points=batch),
                wait=True,
                timeout=self._timeout_seconds(),
            )
        if stale_ids:
            remaining = self.client.retrieve(
                collection_name=self.contract_collection,
                ids=stale_ids,
                with_payload=False,
                with_vectors=False,
                timeout=self._timeout_seconds(),
            )
            if remaining:
                raise QdrantIndexingError("Qdrant stale point reconciliation could not be verified")
        logger.info(
            "qdrant_contract_points_reconciled",
            extra={"request_id": request_id, "contract_id": contract_id,
                   "provider": "qdrant", "stage": "qdrant_reconciliation",
                   "item_count": len(keep_ids), "stale_point_count": len(stale_ids),
                   "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                   "outcome": "ok"},
        )
        return len(keep_ids)

    def search_dense(self, query_vector: List[float], contract_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Searches dense embeddings with a hard contract_id payload filter."""
        self._validate_embedding_fingerprint(self.contract_collection)
        query_filter = qmodels.Filter(
            must=[
                qmodels.FieldCondition(
                    key="contract_id",
                    match=qmodels.MatchValue(value=contract_id)
                ),
                qmodels.FieldCondition(
                    key="is_parent",
                    match=qmodels.MatchValue(value=False)
                )
            ]
        )

        results = self.client.query_points(
            collection_name=self.contract_collection,
            query=query_vector,
            query_filter=query_filter,
            limit=limit,
            with_payload=True
        ).points

        return self._format_dense_hits(results)

    @staticmethod
    def _format_dense_hits(results) -> List[Dict[str, Any]]:
        return [
            {
                "chunk_id": (hit.payload or {}).get("chunk_id"),
                "score": hit.score,
                "content": (hit.payload or {}).get("content"),
                "page_number": (hit.payload or {}).get("page_number"),
                "parent_id": (hit.payload or {}).get("parent_id"),
                "section_title": (hit.payload or {}).get("section_title"),
            }
            for hit in results
        ]

    def search_dense_batch(
        self, query_vectors: List[List[float]], contract_id: str, limit: int = 20
    ) -> List[List[Dict[str, Any]]]:
        """Search several vectors for one contract in one Qdrant round trip.

        The result list preserves request order. Older qdrant-client versions
        without query_batch_points use the existing single-query method.
        """
        if not query_vectors:
            return []
        self._validate_embedding_fingerprint(self.contract_collection)
        for vector in query_vectors:
            if len(vector) != settings.EMBEDDING_DIMENSIONS or not all(
                isinstance(value, (int, float)) and math.isfinite(value) for value in vector
            ):
                raise ValueError("Qdrant query vector has an invalid configured dimension or value")

        batch_query = getattr(self.client, "query_batch_points", None)
        query_request = getattr(qmodels, "QueryRequest", None)
        if not callable(batch_query) or query_request is None:
            logger.info("qdrant_batch_query_unavailable_using_single_queries", extra={
                "collection": self.contract_collection, "contract_id": contract_id,
                "item_count": len(query_vectors),
            })
            return [self.search_dense(vector, contract_id, limit) for vector in query_vectors]

        query_filter = qmodels.Filter(must=[
            qmodels.FieldCondition(
                key="contract_id", match=qmodels.MatchValue(value=contract_id)
            ),
            qmodels.FieldCondition(
                key="is_parent", match=qmodels.MatchValue(value=False)
            ),
        ])
        requests = [
            query_request(query=vector, filter=query_filter, limit=limit, with_payload=True)
            for vector in query_vectors
        ]
        responses = batch_query(
            collection_name=self.contract_collection,
            requests=requests,
            timeout=self._timeout_seconds(),
        )
        if len(responses) != len(query_vectors):
            raise QdrantIndexingError(
                f"Qdrant returned {len(responses)} search results for {len(query_vectors)} queries"
            )
        return [self._format_dense_hits(response.points) for response in responses]

    # ----------------------------------------------------
    # Indian Legal Corpus Operations
    # ----------------------------------------------------
    def upsert_legal_points(self, points: List[Dict[str, Any]]):
        """Batch upserts statutory sections and judgments into indian_legal_corpus."""
        self._validate_embedding_fingerprint(self.legal_collection)
        qdrant_points = [
            qmodels.PointStruct(
                id=p["id"],
                vector=p["vector"],
                payload={
                    "legal_id": p["id"],
                    "document_type": p["document_type"], # "STATUTE_SECTION" or "COURT_JUDGMENT"
                    "act_name": p.get("act_name"),
                    "act_year": p.get("act_year"),
                    "section_number": p.get("section_number"),
                    "title": p.get("title"),
                    "content": p["content"],
                    "case_title": p.get("case_title"),
                    "neutral_citation": p.get("neutral_citation"),
                    "ratio_decidendi": p.get("ratio_decidendi"),
                    "court_name": p.get("court_name"),
                    "judgment_date": str(p.get("judgment_date", "")),
                    "source_url": p.get("source_url"),
                    "status": p.get("status", "CURRENT")
                }
            )
            for p in points
        ]

        batch_size = 100
        for i in range(0, len(qdrant_points), batch_size):
            batch = qdrant_points[i:i + batch_size]
            self.client.upsert(
                collection_name=self.legal_collection,
                points=batch
            )
        logger.info(f"Indexed {len(points)} points into {self.legal_collection}.")

    def search_legal_corpus(
        self,
        query_vector: List[float],
        document_type: Optional[str] = None,
        act_name: Optional[str] = None,
        limit: int = 10
    ) -> List[Dict[str, Any]]:
        """Searches the Indian Legal Corpus with optional metadata filters."""
        self._validate_embedding_fingerprint(self.legal_collection)
        must_conditions = []
        if document_type:
            must_conditions.append(
                qmodels.FieldCondition(key="document_type", match=qmodels.MatchValue(value=document_type))
            )
        if act_name:
            must_conditions.append(
                qmodels.FieldCondition(key="act_name", match=qmodels.MatchValue(value=act_name))
            )

        # The collection carries one internal sentinel point that records the
        # embedding-space fingerprint. Keep it out of legal search results.
        must_not_conditions = [
            qmodels.FieldCondition(
                key="contractiq_internal",
                match=qmodels.MatchValue(value="embedding_fingerprint"),
            )
        ]
        query_filter = qmodels.Filter(must=must_conditions, must_not=must_not_conditions)

        results = self.client.query_points(
            collection_name=self.legal_collection,
            query=query_vector,
            query_filter=query_filter,
            limit=limit,
            with_payload=True
        ).points

        return [
            {
                "legal_id": (hit.payload or {}).get("legal_id"),
                "score": hit.score,
                "document_type": (hit.payload or {}).get("document_type"),
                "act_name": (hit.payload or {}).get("act_name"),
                "act_year": (hit.payload or {}).get("act_year"),
                "section_number": (hit.payload or {}).get("section_number"),
                "title": (hit.payload or {}).get("title"),
                "content": (hit.payload or {}).get("content"),
                "case_title": (hit.payload or {}).get("case_title"),
                "neutral_citation": (hit.payload or {}).get("neutral_citation"),
                "ratio_decidendi": (hit.payload or {}).get("ratio_decidendi"),
                "court_name": (hit.payload or {}).get("court_name"),
                "source_url": (hit.payload or {}).get("source_url"),
                "status": (hit.payload or {}).get("status", "CURRENT")
            }
            for hit in results
        ]

qdrant_service = QdrantService()
