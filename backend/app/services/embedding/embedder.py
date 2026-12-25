from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import math
import os
import random
import unicodedata
from typing import Any

from app.core.config import settings
from app.core.observability import profile_stage
from app.core.llm_router import llm_router

logger = logging.getLogger(__name__)


class EmbeddingProviderError(RuntimeError):
    """Safe, actionable embedding-provider failure without document content."""


class EmbeddingProviderUnavailable(EmbeddingProviderError):
    """No dense provider is configured; use the explicit BM25-only path."""


class EmbeddingConfigurationError(EmbeddingProviderError):
    """Configured model and collection dimensions or provider do not agree."""


def _valid_openai_key() -> bool:
    return bool(settings.OPENAI_API_KEY and not settings.OPENAI_API_KEY.startswith("sk-your"))


def configured_embedding_space() -> dict[str, Any]:
    """Resolve one provider deterministically; never change provider on a request error."""
    requested = settings.EMBEDDING_PROVIDER.lower().strip()
    if requested == "auto":
        cloud = bool(os.environ.get("RENDER") or os.environ.get("RAILWAY_ENVIRONMENT")
                     or os.environ.get("FLY_APP_NAME") or settings.ENVIRONMENT.lower() == "production")
        if cloud:
            provider = "openai" if _valid_openai_key() else "bm25"
        elif importlib.util.find_spec("sentence_transformers") is not None:
            provider = "sentence-transformers"
        elif _valid_openai_key():
            provider = "openai"
        else:
            provider = "bm25"
    else:
        provider = requested

    if provider == "openai":
        if not _valid_openai_key():
            raise EmbeddingConfigurationError("EMBEDDING_PROVIDER=openai requires a valid OPENAI_API_KEY")
        model = settings.DEFAULT_EMBEDDING_MODEL
        version = settings.EMBEDDING_MODEL_VERSION or f"configured-model:{model}"
    elif provider in {"sentence-transformers", "sentence_transformers"}:
        provider = "sentence-transformers"
        model = settings.SENTENCE_TRANSFORMER_MODEL
        version = settings.EMBEDDING_MODEL_VERSION or f"sentence-transformers:{model}"
    elif provider == "bm25":
        return {
            "provider": "bm25", "model": "none", "model_version": "sparse-only-v1",
            "dimensions": 0, "preprocessing_version": "legal-tokenizer-v1",
        }
    else:
        raise EmbeddingConfigurationError(
            "EMBEDDING_PROVIDER must be one of auto, openai, sentence-transformers, or bm25"
        )

    return {
        "provider": provider,
        "model": model,
        "model_version": version,
        "dimensions": settings.EMBEDDING_DIMENSIONS,
        "preprocessing_version": "raw-text-v1",
    }


def embedding_space_fingerprint() -> str:
    payload = json.dumps(configured_embedding_space(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _embedding_quota_exhausted(exc: Exception) -> bool:
    code = str(getattr(exc, "code", "") or "").lower()
    if code == "insufficient_quota":
        return True
    msg = str(exc).lower()
    return "no credits remaining" in msg or "exceeded your current quota" in msg


def _embedding_retryable(exc: Exception) -> bool:
    if _embedding_quota_exhausted(exc):
        return False
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    return isinstance(exc, (TimeoutError, ConnectionError, OSError)) or type(exc).__name__ in {
        "APITimeoutError", "APIConnectionError", "TimeoutException", "ConnectError"
    }


def _embedding_failure_message(exc: Exception) -> str:
    if _embedding_quota_exhausted(exc):
        return "Embedding provider quota exhausted (insufficient_quota)"
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return f"Embedding provider rejected credentials (HTTP {status})"
    if status == 429:
        return "Embedding provider rate limit persisted after bounded retries (HTTP 429)"
    if isinstance(status, int) and status >= 500:
        return f"Embedding provider remained unavailable after bounded retries (HTTP {status})"
    if _embedding_retryable(exc):
        return "Embedding provider timed out or could not be reached after bounded retries"
    return f"Embedding provider request failed ({type(exc).__name__})"


def _validate_vectors(vectors: list[Any], expected_count: int, expected_dim: int) -> list[list[float]]:
    if len(vectors) != expected_count:
        raise EmbeddingProviderError("Embedding provider returned an incomplete batch")
    validated = []
    for vector in vectors:
        if not isinstance(vector, (list, tuple)) or len(vector) != expected_dim:
            raise EmbeddingProviderError(
                f"Embedding provider returned a vector with incompatible dimensions; expected {expected_dim}"
            )
        if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in vector):
            raise EmbeddingProviderError("Embedding provider returned a malformed vector")
        validated.append([float(value) for value in vector])
    return validated


async def _openai_embeddings(texts: list[str], request_id: str = "unknown") -> list[list[float]]:
    if not texts:
        return []
    expected_dim = settings.EMBEDDING_DIMENSIONS
    batch_size = max(1, int(settings.EMBEDDING_BATCH_SIZE))

    # Deduplicate identical input strings while preserving exact index mapping.
    unique_texts: list[str] = []
    index_by_text: dict[str, int] = {}
    inverse_indices: list[int] = []
    for text in texts:
        idx = index_by_text.get(text)
        if idx is None:
            idx = len(unique_texts)
            index_by_text[text] = idx
            unique_texts.append(text)
        inverse_indices.append(idx)

    batches = [unique_texts[i:i + batch_size] for i in range(0, len(unique_texts), batch_size)]
    semaphore = asyncio.Semaphore(max(1, int(settings.EMBEDDING_MAX_CONCURRENCY)))

    async def _fetch_batch(batch: list[str]) -> list[list[float]]:
        async with semaphore:
            for attempt in range(max(0, settings.EMBEDDING_MAX_RETRIES) + 1):
                try:
                    with profile_stage(
                        "embedding_provider_request", request_id,
                        provider="openai", model=settings.DEFAULT_EMBEDDING_MODEL,
                        request_count=1, item_count=len(batch), batch_size=batch_size,
                        retry_attempt=attempt,
                    ):
                        response = await llm_router.openai.embeddings.create(
                            model=settings.DEFAULT_EMBEDDING_MODEL, input=batch, dimensions=expected_dim,
                            timeout=settings.EMBEDDING_TIMEOUT_SECONDS,
                        )
                    data = list(response.data or [])
                    indices = [getattr(item, "index", None) for item in data]
                    if sorted(indices) != list(range(len(batch))):
                        raise EmbeddingProviderError("Embedding provider returned an incomplete or invalidly ordered batch")
                    vectors = _validate_vectors(
                        [item.embedding for item in sorted(data, key=lambda item: item.index)],
                        len(batch), expected_dim,
                    )
                    embedding_service._record_provider("openai", settings.DEFAULT_EMBEDDING_MODEL)
                    return vectors
                except Exception as exc:
                    retryable = _embedding_retryable(exc)
                    logger.warning("embedding_provider_attempt_failed", extra={
                        "request_id": request_id, "stage": "embedding_generation",
                        "provider": "openai", "model": settings.DEFAULT_EMBEDDING_MODEL,
                        "request_count": 1, "item_count": len(batch), "batch_size": batch_size,
                        "retry_attempt": attempt, "exception_class": type(exc).__name__,
                        "error_class": type(exc).__name__,
                        "safe_error_message": _embedding_failure_message(exc),
                    })
                    if retryable and attempt < settings.EMBEDDING_MAX_RETRIES:
                        await asyncio.sleep(min(4.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.25))
                        continue
                    if isinstance(exc, EmbeddingProviderError):
                        raise
                    raise EmbeddingProviderError(_embedding_failure_message(exc)) from exc
            raise EmbeddingProviderError("Embedding provider exhausted retries")

    if len(batches) == 1:
        unique_vectors = await _fetch_batch(batches[0])
    else:
        batch_results = await asyncio.gather(*(_fetch_batch(batch) for batch in batches))
        unique_vectors = [vec for group in batch_results for vec in group]
    return [unique_vectors[idx] for idx in inverse_indices]


def _stable_feature_hash_embedding(text: str, dim: int) -> list[float]:
    """Stable signed character-feature hash for diagnostics only, never dense RAG.

    This is a lexical hashing representation, not a semantic embedding. Runtime
    selection uses BM25 when no real dense model is configured.
    """
    if dim <= 0:
        raise ValueError("Feature hash dimension must be positive")
    normalized = unicodedata.normalize("NFKC", text).casefold().strip()
    padded = f"  {normalized}  "
    vector = [0.0] * dim
    for width in (2, 3, 4):
        for index in range(max(0, len(padded) - width + 1)):
            feature = padded[index:index + width].encode("utf-8")
            digest = hashlib.blake2b(feature, digest_size=16, person=b"contractiq-v2").digest()
            dimension = int.from_bytes(digest[:8], "little") % dim
            sign = 1.0 if digest[8] & 1 else -1.0
            vector[dimension] += sign / math.sqrt(width)
    norm = math.sqrt(sum(value * value for value in vector))
    if norm:
        vector = [value / norm for value in vector]
    return vector


_model = None
_model_load_lock = asyncio.Lock()


class EmbeddingService:
    def __init__(self):
        self.active_provider = None
        self.active_model = None
        self.active_fingerprint = None

    @property
    def dense_enabled(self) -> bool:
        return configured_embedding_space()["provider"] != "bm25"

    @property
    def fingerprint(self) -> str:
        return embedding_space_fingerprint()

    def _record_provider(self, provider: str, model: str):
        space = configured_embedding_space()
        if (space["provider"], space["model"]) != (provider, model):
            raise EmbeddingConfigurationError("Runtime embedding provider differs from its configured fingerprint")
        fingerprint = self.fingerprint
        if self.active_fingerprint is not None and fingerprint != self.active_fingerprint:
            raise EmbeddingConfigurationError("Embedding configuration changed during process lifetime; reindexing is required")
        self.active_provider, self.active_model, self.active_fingerprint = provider, model, fingerprint
        logger.info("embedding_provider_selected", extra={"provider": provider, "model": model,
                                                             "fingerprint": fingerprint})

    async def get_embedding(self, text: str, request_id: str = "unknown") -> list[float]:
        vectors = await self.get_batch_embeddings([text], request_id=request_id)
        return vectors[0]

    async def get_batch_embeddings(self, texts: list[str], request_id: str = "unknown") -> list[list[float]]:
        if not texts:
            return []
        space = configured_embedding_space()
        provider = space["provider"]
        if provider == "bm25":
            raise EmbeddingProviderUnavailable(
                "No dense embedding provider is configured; the contract audit will use explicit BM25-only retrieval"
            )
        if provider == "openai":
            return await _openai_embeddings(texts, request_id)

        global _model
        try:
            from sentence_transformers import SentenceTransformer
            if _model is None:
                async with _model_load_lock:
                    if _model is None:
                        _model = await asyncio.to_thread(SentenceTransformer, settings.SENTENCE_TRANSFORMER_MODEL)
            output = await asyncio.to_thread(
                _model.encode, texts, convert_to_tensor=False, show_progress_bar=False,
                batch_size=max(1, min(settings.EMBEDDING_BATCH_SIZE, len(texts))),
            )
            vectors = [item.tolist() if hasattr(item, "tolist") else list(item) for item in output]
            vectors = _validate_vectors(vectors, len(texts), settings.EMBEDDING_DIMENSIONS)
            self._record_provider("sentence-transformers", settings.SENTENCE_TRANSFORMER_MODEL)
            return vectors
        except EmbeddingProviderError:
            raise
        except Exception as exc:
            raise EmbeddingProviderError(
                f"Configured SentenceTransformer model could not produce embeddings ({type(exc).__name__}); no fallback was used"
            ) from exc


embedding_service = EmbeddingService()
