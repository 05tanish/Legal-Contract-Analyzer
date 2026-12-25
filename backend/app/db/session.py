from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from app.core.config import settings
import logging
import os

import asyncio

logger = logging.getLogger(__name__)

class Base(DeclarativeBase):
    pass

def normalize_db_url(url: str) -> str:
    if not url:
        return "sqlite+aiosqlite:///./legal_analyzer.db"
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif url.startswith("postgresql://") and not url.startswith("postgresql+asyncpg://"):
        url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif url.startswith("sqlite://") and not url.startswith("sqlite+aiosqlite://"):
        url = url.replace("sqlite://", "sqlite+aiosqlite://", 1)
    elif url.startswith("sqlite:"):
        url = url.replace("sqlite:", "sqlite+aiosqlite:", 1)

    # Clean up sslmode for asyncpg
    if "sslmode=" in url:
        url = url.replace("sslmode=require", "ssl=require")
        url = url.replace("sslmode=prefer", "ssl=prefer")
        url = url.replace("sslmode=disable", "")
        if url.endswith("?") or url.endswith("&"):
            url = url[:-1]
    return url

db_url = normalize_db_url(settings.DATABASE_URL)

# Cloud auto-detection: If deployed on Render/Docker and DATABASE_URL is pointing to localhost with no live Postgres
is_cloud = bool(os.environ.get("RENDER") or os.environ.get("PORT") or os.environ.get("ENVIRONMENT") == "production")
if is_cloud and ("localhost" in db_url or "127.0.0.1" in db_url) and not os.environ.get("DATABASE_URL"):
    logger.info("Cloud environment detected without external DATABASE_URL. Using embedded SQLite for zero-downtime operation.")
    db_url = "sqlite+aiosqlite:///./legal_analyzer.db"

def _build_engine(url: str):
    if "sqlite" in url:
        return create_async_engine(url, echo=False)
    else:
        return create_async_engine(
            url,
            echo=False,
            pool_size=5,
            max_overflow=5,
            pool_recycle=300,
            pool_pre_ping=True,
            connect_args={"command_timeout": 30},
        )

engine = _build_engine(db_url)
_session_factory = None

def get_sessionmaker():
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autocommit=False,
            autoflush=False
        )
    return _session_factory

class _SessionLocalProxy:
    """Proxy object so AsyncSessionLocal() always dispatches to the active engine."""
    def __call__(self, *args, **kwargs):
        return get_sessionmaker()(*args, **kwargs)

AsyncSessionLocal = _SessionLocalProxy()

async def switch_to_sqlite():
    """Fallback to embedded SQLite if primary database is unreachable."""
    global engine, _session_factory, db_url
    fallback_url = "sqlite+aiosqlite:///./legal_analyzer.db"
    logger.warning(f"Switching database engine to high-resilience SQLite fallback: {fallback_url}")
    try:
        await engine.dispose()
    except Exception:
        pass
    db_url = fallback_url
    engine = _build_engine(fallback_url)
    _session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False
    )
    logger.info("Database engine switched to SQLite successfully.")

_REQUIRED_MIGRATION_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "contracts": (
        ("cloudinary_url", "VARCHAR(1024)"),
        ("cloudinary_public_id", "VARCHAR(255)"),
        ("user_id", "VARCHAR(36)"),
        ("is_guest", "BOOLEAN DEFAULT FALSE"),
        ("guest_session_id", "VARCHAR(64)"),
        ("expires_at", "TIMESTAMP"),
        ("cleanup_status", "VARCHAR(30) DEFAULT 'NONE'"),
        ("cleanup_retries", "INTEGER DEFAULT 0"),
        ("audit_lease_owner", "VARCHAR(36)"),
        ("audit_lease_expires_at", "TIMESTAMP"),
    ),
    # Migration 001: audit evidence & coverage columns
    "audit_reports": (
        ("coverage_json", "JSONB"),
        ("potential_risk_score", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
        ("potential_risk_count", "INTEGER NOT NULL DEFAULT 0"),
        ("review_complete", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ),
    # Migrations 001 + 002: finding verification & document-wide match columns
    "risk_findings": (
        ("verification_status", "VARCHAR(32) NOT NULL DEFAULT 'UNVERIFIED'"),
        ("verification_method", "VARCHAR(64)"),
        ("matched_source_evidence", "TEXT"),
        ("verification_confidence", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
        ("analysis_method", "VARCHAR(32) NOT NULL DEFAULT 'llm'"),
        ("document_match_found", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("document_match_pages", "JSONB NOT NULL DEFAULT '[]'::jsonb"),
    ),
}


async def _ensure_postgres_columns(conn) -> list[str]:
    """Check information_schema without table locks and ALTER only missing columns."""
    from sqlalchemy import text

    res = await conn.execute(text(
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' "
        "AND table_name IN ('contracts', 'audit_reports', 'risk_findings')"
    ))
    existing: dict[str, set[str]] = {}
    for table_name, col_name in res.all():
        existing.setdefault(str(table_name), set()).add(str(col_name))

    altered: list[str] = []
    for table_name, cols in _REQUIRED_MIGRATION_COLUMNS.items():
        present = existing.get(table_name, set())
        missing = [(col, ddl) for col, ddl in cols if col not in present]
        if missing:
            clauses = ", ".join(f"ADD COLUMN IF NOT EXISTS {col} {ddl}" for col, ddl in missing)
            await conn.execute(text(f"ALTER TABLE {table_name} {clauses};"))
            altered.append(table_name)
    return altered


async def init_db():
    """Initializes tables on startup with zero-crash SQLite fallback."""
    global engine
    try:
        async with asyncio.timeout(20):
            if "sqlite" in db_url:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
            else:
                # Avoid unconditional create_all + ACCESS EXCLUSIVE ALTER locks on
                # steady-state restarts; run DDL only for missing tables/columns.
                from sqlalchemy import text
                async with engine.begin() as conn:
                    existing_tables_res = await conn.execute(text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                    ))
                    existing_tables = {str(row[0]) for row in existing_tables_res.all()}
                    expected_tables = set(Base.metadata.tables.keys())
                    if not expected_tables.issubset(existing_tables):
                        await conn.run_sync(Base.metadata.create_all)
                    altered = await _ensure_postgres_columns(conn)
                    if altered:
                        logger.info("Applied additive schema migrations for tables: %s", ", ".join(altered))
        logger.info("Database tables initialized successfully with primary engine.")
    except Exception as err:
        if is_cloud:
            logger.exception("production_database_initialization_failed", extra={
                "exception_class": type(err).__name__,
                "safe_error_message": "Configured production database is unavailable; refusing volatile SQLite fallback.",
            })
            raise RuntimeError(
                "Configured production database is unavailable; durable state cannot use an embedded SQLite fallback"
            ) from err
        logger.warning(f"Primary database connection failed or timed out ({err}). Falling back to embedded SQLite for zero-downtime startup...")
        await switch_to_sqlite()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        logger.info("Database initialized successfully with SQLite fallback engine.")

async def get_db():
    """FastAPI dependency for yielding async db sessions."""
    async with get_sessionmaker()() as session:
        try:
            yield session
        finally:
            await session.close()
