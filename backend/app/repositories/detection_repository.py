from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from bson import ObjectId

from ..db.mongodb import get_database
from ..db.repo_logging import instrument_repository

logger = logging.getLogger(__name__)


@instrument_repository
class DetectionRepository:
    """MongoDB repository for detection results."""

    def __init__(self) -> None:
        self.collection_name = "detections"

    async def create_detection_job(
        self,
        assignment_id: str,
        status: str = "pending",
        text_weights: Optional[dict] = None,
        code_weights: Optional[dict] = None,
    ) -> dict:
        """Create a new detection job.

        ``text_weights``/``code_weights`` persist the professor-selected,
        execution-specific parameter weights (ZIP-submission spec Part 6.4)
        so a later report can show which weights produced its scores, and
        so the background job (which only receives ``job_id`` once
        scheduled) can read them back by re-fetching this job document.
        """
        db = get_database()
        collection = db[self.collection_name]

        job_data = {
            "assignment_id": assignment_id,
            "status": status,
            "text_weights": text_weights,
            "code_weights": code_weights,
            "total_tokens": None,
            "estimated_seconds": None,
            "stage": "pending",
            "started_at": None,
            "created_at": datetime.utcnow(),
            "updated_at": datetime.utcnow(),
        }

        result = await collection.insert_one(job_data)
        job_data["id"] = str(result.inserted_id)
        return job_data

    async def get_detection_job(self, job_id: str) -> Optional[dict]:
        """Get detection job by ID."""
        try:
            db = get_database()
            collection = db[self.collection_name]
            job = await collection.find_one({"_id": ObjectId(job_id)})
            if job:
                job["id"] = str(job["_id"])
            return job
        except Exception:
            logger.warning("DetectionRepository.get_detection_job: swallowed exception (returning fallback)", exc_info=True)
            return None

    async def update_detection_job(
        self, job_id: str, status: str, report_id: Optional[str] = None
    ) -> bool:
        """Update detection job status."""
        try:
            db = get_database()
            collection = db[self.collection_name]
            result = await collection.update_one(
                {"_id": ObjectId(job_id)},
                {
                    "$set": {
                        "status": status,
                        "report_id": report_id,
                        "updated_at": datetime.utcnow(),
                    }
                },
            )
            return result.modified_count > 0
        except Exception:
            logger.warning("DetectionRepository.update_detection_job: swallowed exception (returning fallback)", exc_info=True)
            return False

    async def set_job_progress_info(
        self,
        job_id: str,
        *,
        total_tokens: Optional[int] = None,
        estimated_seconds: Optional[float] = None,
        stage: Optional[str] = None,
        started_at: Optional[datetime] = None,
    ) -> bool:
        """Record token-based progress-estimation info (Part 9.3: job id,
        total eligible tokens, estimated duration, start timestamp, current
        stage) without disturbing the job's status fields. Only the fields
        actually passed are updated, so a caller can set just ``stage``
        without clobbering a previously-recorded token count.
        """
        updates: dict = {"updated_at": datetime.utcnow()}
        if total_tokens is not None:
            updates["total_tokens"] = total_tokens
        if estimated_seconds is not None:
            updates["estimated_seconds"] = estimated_seconds
        if stage is not None:
            updates["stage"] = stage
        if started_at is not None:
            updates["started_at"] = started_at

        try:
            db = get_database()
            collection = db[self.collection_name]
            result = await collection.update_one(
                {"_id": ObjectId(job_id)}, {"$set": updates}
            )
            return result.modified_count > 0
        except Exception:
            logger.warning("DetectionRepository.set_job_progress_info: swallowed exception (returning fallback)", exc_info=True)
            return False
