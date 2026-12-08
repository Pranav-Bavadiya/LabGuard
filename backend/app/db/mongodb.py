from __future__ import annotations

import logging
import time
from typing import Optional

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from ..core.settings import get_settings

logger = logging.getLogger(__name__)

_client: Optional[AsyncIOMotorClient] = None
_database: Optional[AsyncIOMotorDatabase] = None


async def connect_to_mongo() -> None:
    """Initialize MongoDB client and verify connectivity."""
    global _client, _database

    if _client is not None and _database is not None:
        logger.debug("MongoDB already connected; reusing existing client")
        return

    settings = get_settings()
    # Never log the URI itself - it contains credentials.
    logger.info("Connecting to MongoDB | db=%s", settings.mongodb_db_name)
    start = time.perf_counter()
    try:
        _client = AsyncIOMotorClient(settings.mongodb_uri)
        await _client.admin.command("ping")
    except Exception:
        logger.critical(
            "MongoDB connection FAILED after %.0f ms | db=%s",
            (time.perf_counter() - start) * 1000,
            settings.mongodb_db_name,
            exc_info=True,
        )
        _client = None
        raise
    _database = _client[settings.mongodb_db_name]
    logger.info(
        "MongoDB connected (ping ok in %.0f ms) | db=%s",
        (time.perf_counter() - start) * 1000,
        settings.mongodb_db_name,
    )


def close_mongo_connection() -> None:
    """Close MongoDB client gracefully."""
    global _client, _database

    if _client is not None:
        _client.close()
        logger.info("MongoDB connection closed")
    else:
        logger.debug("close_mongo_connection called but no active client")

    _client = None
    _database = None


def get_database() -> AsyncIOMotorDatabase:
    """Return active MongoDB database handle."""
    if _database is None:
        logger.error("get_database() called before MongoDB was connected")
        raise RuntimeError("MongoDB is not connected. Call connect_to_mongo() first.")
    return _database
