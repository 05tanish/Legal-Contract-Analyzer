from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List
import os

_backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
_root_dir = os.path.abspath(os.path.join(_backend_dir, ".."))

class Settings(BaseSettings):
    ENVIRONMENT: str = "development"
    PROJECT_NAME: str = "Legal Contract Intelligence Platform"
    API_V1_PREFIX: str = "/api/v1"
    
    # CORS Origins
    CORS_ORIGINS: List[str] = [
        "http://localhost:5173",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:3000",
    ]

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://legal_admin:legal_secret_pass@localhost:5432/legal_analyzer_db"

    # Qdrant Vector Store
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: str = ""
    QDRANT_COLLECTION_NAME: str = "legal_contracts"
    QDRANT_LEGAL_COLLECTION_NAME: str = "indian_legal_corpus"
    QDRANT_ALLOW_IN_MEMORY_FALLBACK: bool = False
    # For legacy non-empty collections, set this to the computed fingerprint
    # only after confirming their vectors were produced by the same space.
    QDRANT_EXPECTED_EMBEDDING_FINGERPRINT: str = ""
    QDRANT_OPERATION_TIMEOUT_SECONDS: int = 10
    QDRANT_UPSERT_BATCH_SIZE: int = 100
    QDRANT_MAX_RETRIES: int = 2

    # Redis / Rate Limiting
    REDIS_URL: str = "redis://localhost:6379/0"
    RATE_LIMIT_ENABLED: bool = True
    # Optional dedicated Redis URL for rate limiting (falls back to REDIS_URL if configured).
    RATE_LIMIT_REDIS_URL: str = ""
    UPSTASH_REDIS_REST_URL: str = ""
    UPSTASH_REDIS_REST_TOKEN: str = ""
    RATE_LIMIT_REDIS_TIMEOUT_SECONDS: float = 1.5
    RATE_LIMIT_REDIS_RETRY_COOLDOWN_SECONDS: float = 15.0
    RATE_LIMIT_FAIL_CLOSED: bool = False
    RATE_LIMIT_TRUST_PROXY_HEADERS: bool = True
    RATE_LIMIT_TRUSTED_PROXY_HOPS: int = 1
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    RATE_LIMIT_AUTH_PER_MINUTE: int = 10
    RATE_LIMIT_UPLOAD_PER_MINUTE: int = 10
    RATE_LIMIT_AUDIT_PER_MINUTE: int = 10
    RATE_LIMIT_CHAT_PER_MINUTE: int = 20
    RATE_LIMIT_ADMIN_PER_MINUTE: int = 5
    RATE_LIMIT_DEFAULT_PER_MINUTE: int = 120

    # LLM Settings
    OPENAI_API_KEY: str = ""
    GROQ_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    DEFAULT_FAST_LLM: str = "gpt-4o-mini"
    DEFAULT_REASONING_LLM: str = "qwen/qwen3.8-27b"  # Active model on Groq account
    DEFAULT_EMBEDDING_MODEL: str = "text-embedding-3-large"
    EMBEDDING_PROVIDER: str = "auto"  # auto, openai, sentence-transformers, or explicit bm25-only
    EMBEDDING_MODEL_VERSION: str = ""
    SENTENCE_TRANSFORMER_MODEL: str = "all-MiniLM-L6-v2"
    EMBEDDING_BATCH_SIZE: int = 64
    EMBEDDING_MAX_CONCURRENCY: int = 2
    # Sentence Transformers (all-MiniLM-L6-v2) produces 384-dim vectors.
    EMBEDDING_DIMENSIONS: int = 384
    EMBEDDING_TIMEOUT_SECONDS: float = 30.0
    EMBEDDING_MAX_RETRIES: int = 2

    # Bounded concurrency for rule-level audit extraction. Keep conservative for
    # shared provider rate limits; deployments can tune after observing latency.
    EXTRACTION_MAX_CONCURRENCY: int = 3
    EXTRACTION_TIMEOUT_SECONDS: float = 45.0
    EXTRACTION_MAX_RETRIES: int = 2
    EXTRACTION_CONTEXT_WINDOW_CHARS: int = 240
    EXTRACTION_MAX_EXCERPTS_PER_RULE: int = 4
    EXTRACTION_GROUP_SIZE: int = 2
    RETRIEVAL_MAX_CONCURRENCY: int = 4
    RETRIEVAL_MAX_RETRIES: int = 1

    # Database-backed indexing worker leases. Multiple worker processes can
    # safely share the same PostgreSQL database without Redis/Celery delivery.
    INDEXING_JOB_LEASE_SECONDS: int = 180
    INDEXING_WORKER_POLL_SECONDS: float = 2.0
    INDEXING_MAINTENANCE_INTERVAL_SECONDS: float = 60.0
    INDEXING_ORPHAN_RECOVERY_SECONDS: int = 300
    INDEXING_SHARED_UPLOADS: bool = False
    # "fast" uses raw PyMuPDF text extraction (~120x faster and far lower RAM than
    # pymupdf4llm layout analysis on small cloud containers). Set "layout" to opt in.
    PDF_PARSER_MODE: str = "fast"

    # Audits use a committed DB lease, renewed separately from graph queries.
    AUDIT_LEASE_SECONDS: int = 180

    # Langfuse Observability
    LANGFUSE_PUBLIC_KEY: str = ""
    LANGFUSE_SECRET_KEY: str = ""
    LANGFUSE_HOST: str = "https://cloud.langfuse.com"

    # Prometheus scrape authentication (also set in the root Compose .env)
    PROMETHEUS_METRICS_TOKEN: str = ""

    # Authentication & Security
    SECRET_KEY: str = "local-development-only-contractiq-secret"
    ACCESS_TOKEN_EXPIRE_DAYS: int = 14
    GOOGLE_CLIENT_ID: str = ""

    # Guest Workflow & Automatic Cleanup
    GUEST_CONTRACT_RETENTION_HOURS: int = 24  # Configurable TTL for guest contracts
    CLEANUP_INTERVAL_MINUTES: int = 15       # Scheduled cleanup frequency

    # Cloudinary Storage
    CLOUDINARY_CLOUD_NAME: str = ""
    CLOUDINARY_API_KEY: str = ""
    CLOUDINARY_API_SECRET: str = ""

    # File Uploads & PDF Malware / Active-Content Scanning
    UPLOAD_DIR: str = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../uploads"))
    MAX_FILE_SIZE_MB: int = 50
    PDF_MALWARE_SCAN_ENABLED: bool = True
    # Optional ClamAV daemon (clamd) over TCP or Unix socket.
    # Ensure clamd StreamMaxLength >= MAX_FILE_SIZE_MB.
    CLAMAV_HOST: str = ""
    CLAMAV_PORT: int = 3310
    CLAMAV_SOCKET_PATH: str = ""
    CLAMAV_TIMEOUT_SECONDS: float = 15.0
    # When ClamAV is configured, production/cloud defaults fail-closed (HTTP 503 on outage).
    PDF_MALWARE_FAIL_CLOSED: bool = False
    PDF_MAX_PAGES: int = 500
    PDF_MAX_XREF_OBJECTS: int = 25000
    PDF_REQUIRE_VALID_STRUCTURE: bool = False

    def model_post_init(self, __context):
        production_runtime = self.ENVIRONMENT.lower() == "production" or bool(os.environ.get("RENDER"))
        if production_runtime and (
            len(self.SECRET_KEY) < 32
            or self.SECRET_KEY == "local-development-only-contractiq-secret"
            or self.SECRET_KEY.startswith("replace-with-")
        ):
            raise ValueError("Set a unique SECRET_KEY of at least 32 characters in production")
        if not os.path.isabs(self.UPLOAD_DIR):
            self.UPLOAD_DIR = os.path.abspath(os.path.join(_root_dir, self.UPLOAD_DIR.lstrip("./")))
        os.makedirs(self.UPLOAD_DIR, exist_ok=True)

    model_config = SettingsConfigDict(
        env_file=[
            os.path.join(_backend_dir, ".env"),
            os.path.join(_root_dir, ".env"),
            ".env"
        ],
        env_file_encoding="utf-8",
        extra="ignore"
    )

settings = Settings()

