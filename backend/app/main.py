import os
import sys

# Ensure backend root is always first on sys.path regardless of where uvicorn is invoked from
_backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

# Ensure user site-packages are registered if running under user install
_user_site = os.path.expanduser("~/Library/Python/3.12/lib/python/site-packages")
if os.path.exists(_user_site) and _user_site not in sys.path:
    sys.path.append(_user_site)

# Polyfill 'packaging' for langchain_core/langgraph if not installed as standalone top-level package
if 'packaging' not in sys.modules:
    try:
        import packaging
    except ImportError:
        for vendor_prefix in ['setuptools._vendor.packaging', 'pip._vendor.packaging']:
            try:
                base = __import__(vendor_prefix, fromlist=['packaging'])
                sys.modules['packaging'] = base
                for sub in ['version', 'specifiers', 'requirements', 'markers', 'tags', 'utils']:
                    try:
                        smod = __import__(f'{vendor_prefix}.{sub}', fromlist=[sub])
                        sys.modules[f'packaging.{sub}'] = smod
                    except Exception:
                        pass
                break
            except Exception:
                pass

from fastapi import FastAPI, Depends, Request, Response, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager
import asyncio
import logging
import secrets

from app.core.config import settings
from app.core.observability import RequestObservabilityMiddleware, configure_logging, metrics_response
from app.core.rate_limiter import RateLimitMiddleware, rate_limiter
from app.db.session import engine, Base, get_db
import app.db.models  # Ensures all ORM models are registered with Base.metadata

# JSON to stdout is collected by Grafana Alloy from the Docker log driver.
configure_logging(os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("legal_contract_analyzer")

async def periodic_guest_cleanup_worker():
    """Background worker that runs periodically to purge expired guest contracts."""
    from app.services.cleanup.guest_cleanup_service import guest_cleanup_service
    from app.db.session import AsyncSessionLocal

    interval_seconds = max(60, settings.CLEANUP_INTERVAL_MINUTES * 60)
    logger.info(f"Started automated guest contract cleanup task (runs every {settings.CLEANUP_INTERVAL_MINUTES}m).")

    while True:
        try:
            await asyncio.sleep(interval_seconds)
            async with AsyncSessionLocal() as session:
                await guest_cleanup_service.run_cleanup(session)
        except asyncio.CancelledError:
            logger.info("Automated guest cleanup task stopped.")
            break
        except Exception as e:
            logger.error(f"Error in automated guest cleanup task: {e}")
            await asyncio.sleep(30)

async def background_seed_worker():
    """Seeds the Indian legal knowledge base asynchronously in the background so HTTP server opens immediately."""
    await asyncio.sleep(2)
    try:
        import sys
        import os as _os
        backend_root = _os.path.abspath(_os.path.join(_os.path.dirname(__file__), "../.."))
        if backend_root not in sys.path:
            sys.path.insert(0, backend_root)

        from scripts.seed_indian_law import seed_indian_legal_corpus
        from app.db.session import AsyncSessionLocal
        from app.db.models import LegalStatute
        from sqlalchemy import select
        async with AsyncSessionLocal() as session:
            res = await session.execute(select(LegalStatute).limit(1))
            if not res.scalars().first():
                logger.info("Indian Legal Corpus is empty. Running background initial seeding...")
                await seed_indian_legal_corpus()
                logger.info("Indian Legal Corpus seeded successfully in background.")
    except Exception as e:
        logger.warning(f"Background corpus seeding note: {e}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: ensure tables exist and directories exist
    logger.info("Initializing Legal Contract Analyzer services...")
    os.makedirs(settings.UPLOAD_DIR, exist_ok=True)

    # Initialize database with automatic fallback
    try:
        from app.db.session import init_db
        await init_db()
    except Exception as e:
        logger.error(f"Database initialization non-fatal warning: {e}")

    from app.services.clause_detection.detector import clause_detector
    from app.services.security.pdf_scanner import pdf_scanner_diagnostics
    cd_diag = clause_detector.get_diagnostics()
    scan_diag = pdf_scanner_diagnostics()
    rl_diag = rate_limiter.get_diagnostics()
    logger.info(
        "Clause detector startup status: mode=%s loaded=%s model_dir=%s classifier=%s categories=%d",
        cd_diag["mode"],
        cd_diag["loaded"],
        cd_diag["model_dir"],
        cd_diag["classifier_class"],
        cd_diag["categories_count"],
        extra={
            "stage": "clause_detector_startup",
            "outcome": "ok" if cd_diag["loaded"] else "degraded",
            "model": cd_diag["classifier_class"],
            "item_count": cd_diag["categories_count"],
        },
    )
    logger.info(
        "PDF scanner startup status: enabled=%s clamav_configured=%s fail_closed=%s",
        scan_diag["enabled"],
        scan_diag["clamav_configured"],
        scan_diag["fail_closed"],
        extra={"stage": "pdf_scanner_startup", "outcome": "ok" if scan_diag["enabled"] else "skipped"},
    )
    logger.info(
        "Rate limiter startup status: enabled=%s backend=%s redis_configured=%s fail_closed=%s",
        rl_diag["enabled"],
        rl_diag["backend"],
        rl_diag["redis_configured"],
        rl_diag["fail_closed"],
        extra={"stage": "rate_limiter_startup", "outcome": "ok" if rl_diag["enabled"] else "skipped"},
    )

    # Start background workers (non-blocking!)
    cleanup_task = asyncio.create_task(periodic_guest_cleanup_worker())
    seed_task = None
    if os.environ.get("AUTO_SEED", "").lower() in ("true", "1"):
        seed_task = asyncio.create_task(background_seed_worker())

    yield

    # Shutdown
    cleanup_task.cancel()
    if seed_task:
        seed_task.cancel()
    try:
        await cleanup_task
    except asyncio.CancelledError:
        pass
    if seed_task:
        try:
            await seed_task
        except asyncio.CancelledError:
            pass

    try:
        await rate_limiter.close()
    except Exception:
        pass
    try:
        from app.db.session import engine
        await engine.dispose()
    except Exception:
        pass
    logger.info("Database connection closed.")

app = FastAPI(
    title=settings.PROJECT_NAME,
    description="Enterprise-Grade Agentic Legal Contract RAG & Redlining API",
    version="2.0.0",
    lifespan=lifespan
)

# Register inner-to-outer: RequestObservabilityMiddleware wraps RateLimitMiddleware
# so 429/503 responses are metered, while CORSMiddleware stays outside both.
app.add_middleware(RateLimitMiddleware)
app.add_middleware(RequestObservabilityMiddleware)


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request):
    """Expose metrics only to a caller with the configured scrape token."""
    token = settings.PROMETHEUS_METRICS_TOKEN
    if not token:
        raise HTTPException(status_code=503, detail="Metrics endpoint is not configured")
    # Read the bearer token directly from the header; never log it.
    supplied = request.headers.get("authorization", "")
    if not secrets.compare_digest(supplied, f"Bearer {token}"):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return metrics_response()

# CORS Middleware (Allows localhost, Vercel, Render, Railway, and production domains)
_cors_origins = list(settings.CORS_ORIGINS) if hasattr(settings, "CORS_ORIGINS") else ["*"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_origin_regex=r"^https?://.*$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Intercept and answer HEAD health checks (Render, AWS, cloud load balancers)
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

class HeadMethodMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.method == "HEAD":
            path = request.url.path
            if path in ("/", "/health", f"{settings.API_V1_PREFIX}/health") or path.startswith("/assets"):
                return Response(status_code=200, media_type="text/html")
        return await call_next(request)

app.add_middleware(HeadMethodMiddleware)

# Health Check
@app.api_route("/health", methods=["GET", "HEAD"], tags=["System"])
@app.api_route(f"{settings.API_V1_PREFIX}/health", methods=["GET", "HEAD"], tags=["System"])
async def health_check():
    from app.services.clause_detection.detector import clause_detector
    from app.services.security.pdf_scanner import pdf_scanner_diagnostics

    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "environment": settings.ENVIRONMENT,
        "qdrant_url": settings.QDRANT_URL,
        "version": "2.0.0",
        "clause_detector": clause_detector.get_diagnostics(),
        "pdf_scanner": pdf_scanner_diagnostics(),
        "rate_limiter": rate_limiter.get_diagnostics(),
    }

# Mount static uploads directory for direct PDF viewing if needed
if os.path.exists(settings.UPLOAD_DIR):
    app.mount("/static/uploads", StaticFiles(directory=settings.UPLOAD_DIR), name="uploads")

# Include API routes (will be populated in Phase 5)
from app.api.v1.auth import router as auth_router
from app.api.v1.contracts import router as contracts_router
from app.api.v1.audit import router as audit_router
from app.api.v1.playbooks import router as playbooks_router
from app.api.v1.chat import router as chat_router
from app.api.v1.legal import router as legal_router

app.include_router(auth_router, prefix=f"{settings.API_V1_PREFIX}/auth", tags=["Authentication"])
app.include_router(contracts_router, prefix=f"{settings.API_V1_PREFIX}/contracts", tags=["Contracts"])
app.include_router(audit_router, prefix=f"{settings.API_V1_PREFIX}/audit", tags=["Audit & Redlining"])
app.include_router(playbooks_router, prefix=f"{settings.API_V1_PREFIX}/playbooks", tags=["Playbooks"])
app.include_router(chat_router, prefix=f"{settings.API_V1_PREFIX}/chat", tags=["Contract & Legal QA"])
app.include_router(legal_router, prefix=f"{settings.API_V1_PREFIX}/legal", tags=["Indian Legal Research"])

@app.post(f"{settings.API_V1_PREFIX}/system/cleanup", tags=["System"])
async def trigger_manual_cleanup(
    db = Depends(get_db)
):
    """Manually triggers the background expired guest contract cleanup job."""
    from app.services.cleanup.guest_cleanup_service import guest_cleanup_service
    report = await guest_cleanup_service.run_cleanup(db)
    return report

# Serve production frontend Single Page Application (SPA) if dist directory exists
_dist_candidates = [
    "/app/frontend/dist",
    os.path.join(_backend_dir, "../frontend/dist"),
    os.path.join(_backend_dir, "frontend/dist"),
    os.path.join(_backend_dir, "dist"),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../frontend/dist")),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../../dist")),
]
_frontend_dist = next((cand for cand in _dist_candidates if os.path.exists(cand) and os.path.exists(os.path.join(cand, "index.html"))), None)

if _frontend_dist:
    logger.info(f"Serving production frontend SPA from {_frontend_dist}")
    _assets_dir = os.path.join(_frontend_dist, "assets")
    if os.path.exists(_assets_dir):
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="spa_assets")

    from fastapi.responses import FileResponse
    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_spa(request: Request, full_path: str):
        if full_path.startswith("api") or full_path in ("health", "docs", "redoc", "openapi.json"):
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="Not Found")
        if request.method == "HEAD":
            return Response(status_code=200, media_type="text/html")
        target_file = os.path.join(_frontend_dist, full_path)
        if os.path.exists(target_file) and os.path.isfile(target_file):
            return FileResponse(target_file)
        return FileResponse(
            os.path.join(_frontend_dist, "index.html"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
        )
else:
    from fastapi.responses import JSONResponse
    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def root_fallback(request: Request):
        if request.method == "HEAD":
            return Response(status_code=200, media_type="application/json")
        return JSONResponse({
            "status": "online",
            "service": settings.PROJECT_NAME,
            "version": "2.0.0",
            "docs": "/docs",
            "health": "/health"
        })



