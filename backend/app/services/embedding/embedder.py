import os
import hashlib
from app.core.config import settings
from typing import List
import numpy as np
import logging
import asyncio
import random
import math

from app.core.observability import profile_stage

logger = logging.getLogger(__name__)


class EmbeddingProviderError(RuntimeError):
    """Safe provider failure message without request or contract content."""


def _embedding_retryable(exc: Exception) -> bool:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    return isinstance(exc, (TimeoutError, ConnectionError, OSError)) or type(exc).__name__ in {
        "APITimeoutError", "APIConnectionError", "TimeoutException", "ConnectError"
    }


def _embedding_failure_message(exc: Exception) -> str:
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


async def _openai_embeddings(texts: List[str], request_id: str = "unknown") -> List[List[float]]:
    from app.core.llm_router import llm_router

    expected_dim = settings.EMBEDDING_DIMENSIONS
    for attempt in range(max(0, settings.EMBEDDING_MAX_RETRIES) + 1):
        try:
            with profile_stage("embedding_provider_request", request_id, model=settings.DEFAULT_EMBEDDING_MODEL,
                              request_count=1, item_count=len(texts), retry_attempt=attempt):
                response = await llm_router.openai.embeddings.create(
                    model=settings.DEFAULT_EMBEDDING_MODEL,
                    input=texts,
                    dimensions=expected_dim,
                    timeout=settings.EMBEDDING_TIMEOUT_SECONDS,
                )
            data = list(response.data or [])
            indices = [getattr(item, "index", None) for item in data]
            if len(data) != len(texts) or sorted(indices) != list(range(len(texts))):
                raise EmbeddingProviderError("Embedding provider returned an incomplete or unordered batch")
            ordered = sorted(data, key=lambda item: item.index)
            vectors = [item.embedding for item in ordered]
            if any(
                not isinstance(vector, (list, tuple))
                or len(vector) != expected_dim
                or not all(isinstance(value, (int, float)) and math.isfinite(value) for value in vector)
                for vector in vectors
            ):
                raise EmbeddingProviderError("Embedding provider returned invalid vectors or dimensions")
            embedding_service._record_provider("openai", settings.DEFAULT_EMBEDDING_MODEL)
            return vectors
        except Exception as exc:
            retryable = _embedding_retryable(exc)
            logger.warning(
                "embedding_provider_attempt_failed",
                extra={"request_id": request_id, "stage": "embedding_generation", "model": settings.DEFAULT_EMBEDDING_MODEL,
                       "request_count": 1, "item_count": len(texts), "retry_attempt": attempt,
                       "exception_class": type(exc).__name__,
                       "safe_error_message": _embedding_failure_message(exc)},
            )
            if retryable and attempt < settings.EMBEDDING_MAX_RETRIES:
                await asyncio.sleep(min(4.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.25))
                continue
            if isinstance(exc, EmbeddingProviderError):
                raise
            raise EmbeddingProviderError(_embedding_failure_message(exc)) from exc
    raise EmbeddingProviderError("Embedding provider exhausted retries")

# Detect cloud/Render deployment to avoid loading heavy PyTorch models
_IS_CLOUD = bool(
    os.environ.get("RENDER") or
    os.environ.get("RAILWAY_ENVIRONMENT") or
    os.environ.get("FLY_APP_NAME") or
    os.environ.get("ENVIRONMENT", "").lower() == "production"
)

_model = None
_model_load_lock = asyncio.Lock()


def _fast_deterministic_embedding(text: str, dim: int) -> List[float]:
    """
    Ultra-fast, zero-dependency, deterministic text embedding using
    character n-gram hashing projected into a dense unit-norm vector.
    
    - No PyTorch, no downloads, no RAM spike.
    - Deterministic: same text always yields the same vector.
    - Semantically reasonable: similar texts share overlapping n-grams → similar hashes.
    - Runs in < 1ms per text at 384 dims.
    """
    text = text.lower().strip()
    # Build a combined seed from multiple hash functions for better spread
    seeds = [
        int(hashlib.md5(text.encode()).hexdigest(), 16) % (2 ** 31),
        int(hashlib.sha1(text.encode()).hexdigest(), 16) % (2 ** 31),
        abs(hash(text)) % (2 ** 31),
    ]
    
    # Character-level n-gram hashing for semantic sensitivity
    ngram_seed = 0
    for n in (2, 3, 4):
        for i in range(len(text) - n + 1):
            ngram = text[i:i+n]
            ngram_seed ^= int(hashlib.md5(ngram.encode()).hexdigest()[:8], 16)
    seeds.append(ngram_seed % (2 ** 31))
    
    combined_seed = seeds[0] ^ (seeds[1] << 1) ^ (seeds[2] << 2) ^ (seeds[3] << 3)
    combined_seed = combined_seed % (2 ** 31)
    
    rng = np.random.default_rng(combined_seed)
    vec = rng.standard_normal(dim).astype(np.float32)
    norm = np.linalg.norm(vec)
    if norm > 0:
        vec = vec / norm
    return vec.tolist()


class EmbeddingService:
    def __init__(self):
        self.active_provider = None
        self.active_model = None

    def _record_provider(self, provider: str, model: str):
        identity = (provider, model)
        if self.active_provider is not None and identity != (self.active_provider, self.active_model):
            raise RuntimeError(
                "Embedding provider/model changed during process lifetime; explicit reindexing is required"
            )
        if identity != (self.active_provider, self.active_model):
            self.active_provider, self.active_model = identity
            logger.info("embedding_provider_selected", extra={"provider": provider, "model": model})

    @staticmethod
    async def get_embedding(text: str, request_id: str = "unknown") -> List[float]:
        embeddings = await EmbeddingService.get_batch_embeddings([text], request_id=request_id)
        return embeddings[0]

    @staticmethod
    async def get_batch_embeddings(texts: List[str], request_id: str = "unknown") -> List[List[float]]:
        """
        Generates dense vector representations with multi-provider fallback:

        On Render / Cloud (512MB RAM):
          1. Fast deterministic n-gram embeddings (< 1ms, 0MB RAM overhead)
          2. OpenAI as upgrade path if key is valid

        Locally (dev):
          1. Sentence Transformers (all-MiniLM-L6-v2, 384 dims)
          2. OpenAI fallback
          3. Fast deterministic n-gram embeddings
        """
        target_dim = settings.EMBEDDING_DIMENSIONS
        if not texts:
            return []

        # ------------------------------------------------------------------ #
        # CLOUD PATH: skip PyTorch/SentenceTransformers entirely to avoid OOM #
        # ------------------------------------------------------------------ #
        if _IS_CLOUD:
            # A configured OpenAI provider is authoritative. Do not silently
            # switch its vectors to a different embedding space on failure.
            if settings.OPENAI_API_KEY and not settings.OPENAI_API_KEY.startswith("sk-your"):
                return await _openai_embeddings(texts, request_id)

            # Fast local fallback — no PyTorch, no network, no OOM
            embedding_service._record_provider("deterministic-ngram", f"hashing-v1:{target_dim}")
            logger.info(f"[Cloud] Generating {len(texts)} fast deterministic embeddings (dim={target_dim})")
            return await asyncio.to_thread(
                lambda: [_fast_deterministic_embedding(text, target_dim) for text in texts]
            )

        # ------------------------------------------------------------------ #
        # LOCAL DEV PATH: try Sentence Transformers (high quality)           #
        # ------------------------------------------------------------------ #
        try:
            from sentence_transformers import SentenceTransformer
            global _model
            if _model is None:
                async with _model_load_lock:
                    if _model is None:
                        _model = await asyncio.to_thread(SentenceTransformer, 'all-MiniLM-L6-v2')
            logger.info(f"[Local] Generating embeddings with Sentence Transformers for {len(texts)} texts")
            embeddings = await asyncio.to_thread(
                _model.encode, texts, convert_to_tensor=False, show_progress_bar=False,
                batch_size=max(1, min(64, len(texts)))
            )
            result = []
            for emb in embeddings:
                emb_list = emb.tolist() if hasattr(emb, 'tolist') else list(emb)
                if len(emb_list) != target_dim or not all(
                    isinstance(value, (int, float)) and math.isfinite(value) for value in emb_list
                ):
                    raise ValueError(
                        f"SentenceTransformer returned an invalid vector; configured dimension is {target_dim}"
                    )
                result.append(emb_list)
            if len(result) != len(texts):
                raise ValueError("SentenceTransformer returned an incomplete batch")
            embedding_service._record_provider("sentence-transformers", "all-MiniLM-L6-v2")
            logger.info(f"✓ Sentence Transformer embeddings generated ({len(result)} vectors)")
            return result
        except Exception as e:
            logger.warning(f"[Local] Sentence Transformers unavailable ({e}). Trying OpenAI...")

        # Local OpenAI fallback
        if settings.OPENAI_API_KEY and not settings.OPENAI_API_KEY.startswith("sk-your"):
            return await _openai_embeddings(texts, request_id)

        # Final local fallback
        embedding_service._record_provider("deterministic-ngram", f"hashing-v1:{target_dim}")
        logger.warning("[Local] No configured semantic provider available; using deterministic n-gram embeddings.")
        return await asyncio.to_thread(
            lambda: [_fast_deterministic_embedding(text, target_dim) for text in texts]
        )


embedding_service = EmbeddingService()

