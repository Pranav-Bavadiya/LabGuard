from __future__ import annotations

import logging
import platform
import sys
import time

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from .api.router import router as api_router
from .core.settings import get_settings
from .core.logging import setup_logging
from .core.middleware import register_logging
from .db.indexes import ensure_indexes
from .db.mongodb import close_mongo_connection, connect_to_mongo

# Initialize logging at module load time
setup_logging()
logger = logging.getLogger(__name__)

settings = get_settings()
app = FastAPI(title=settings.app_name)

# Request logging + exception handlers. Registered BEFORE CORS so CORS stays the
# outermost middleware (CORS headers are then present even on logged errors).
register_logging(app)

# Configure CORS

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],   # local Next.js dev
    allow_origin_regex=r"https://.*\.vercel\.app",  # all Vercel deployments
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(api_router, prefix="/api/v1")

@app.get("/")
async def root():
    """Root endpoint - returns API documentation."""
    logger.debug("Root endpoint accessed")
    return JSONResponse({
        "message": "Plagiarism Detection API",
        "version": "1.0.0",
        "documentation": "http://127.0.0.1:8001/docs",
        "openapi": "http://127.0.0.1:8001/openapi.json",
        "api_base": "/api/v1",
    })


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    """Handle favicon requests to prevent 404 errors."""
    return Response(status_code=204)


@app.on_event("startup")
async def startup_event() -> None:
    started = time.perf_counter()
    logger.info(
        "Application startup | app=%s python=%s platform=%s db=%s",
        settings.app_name,
        sys.version.split()[0],
        platform.platform(),
        settings.mongodb_db_name,
    )
    logger.info(
        "Config | smtp_configured=%s google_oauth_configured=%s password_reset_url_set=%s",
        bool(settings.smtp_host),
        bool(settings.google_oauth_client_id),
        bool(settings.password_reset_url),
    )
    if settings.jwt_secret == "your-secret-key-change-in-production":
        logger.warning("JWT secret is the insecure default - set JWT_SECRET in .env")
    try:
        await connect_to_mongo()
        await ensure_indexes()
    except Exception:
        logger.critical("Startup failed while initialising the database", exc_info=True)
        raise
    logger.info(
        "Application startup complete in %.0f ms", (time.perf_counter() - started) * 1000
    )


@app.on_event("shutdown")
async def shutdown_event() -> None:
    logger.info("Application shutdown event triggered")
    close_mongo_connection()
    logger.info("MongoDB connection closed")
