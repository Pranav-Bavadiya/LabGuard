from __future__ import annotations

import base64
import json
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from ...services.detection_service import PlagiarismConfig, PlagiarismDetector
from ...db.schemas.weights_schema import CodeWeights, TextWeights

try:
    from ...services.detection_orchestration_service import (
        DetectionOrchestrationService,
    )
except ModuleNotFoundError:  # keep API importable even if orchestration isn't present
    DetectionOrchestrationService = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

router = APIRouter()
if DetectionOrchestrationService is not None:
    detection_service = DetectionOrchestrationService()
else:
    detection_service = None

bearer_scheme = HTTPBearer(auto_error=False)


def _require_auth_credentials(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> HTTPAuthorizationCredentials:
    if credentials is None:
        logger.warning("Detection endpoint called without credentials")
        raise HTTPException(status_code=401, detail="Not authenticated")
    return credentials


def _decode_token_payload(credentials: HTTPAuthorizationCredentials) -> dict:
    try:
        payload_segment = credentials.credentials.split(".")[1]
        payload_segment += "=" * (-len(payload_segment) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_segment).decode("utf-8"))
    except (IndexError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail="Invalid token") from exc


def _require_valid_token(credentials: HTTPAuthorizationCredentials) -> None:
    token_payload = _decode_token_payload(credentials)
    if not token_payload.get("user_id") and not token_payload.get("sub"):
        logger.warning("Detection: token has no user id")
        raise HTTPException(status_code=401, detail="Invalid token")


class DetectionRunRequest(BaseModel):
    assignment_id: str
    force: bool = False
    # Professor-configurable, execution-only weights (Part 6). ``None``
    # keeps the pre-existing hardcoded pipeline defaults untouched; when
    # provided, each must independently sum to 100 (validated here AND
    # again by the Pydantic models below -- Part 6.4 "validate on both
    # frontend and backend").
    text_weights: TextWeights | None = None
    code_weights: CodeWeights | None = None


@router.post("/run", status_code=status.HTTP_202_ACCEPTED)
async def run_detection(
    payload: DetectionRunRequest,
    background_tasks: BackgroundTasks,
    credentials: HTTPAuthorizationCredentials = Depends(_require_auth_credentials),
) -> dict:
    _require_valid_token(credentials)
    logger.info(
        "Detection run requested | assignment_id=%s force=%s custom_text_weights=%s custom_code_weights=%s",
        payload.assignment_id,
        payload.force,
        payload.text_weights.model_dump() if payload.text_weights else None,
        payload.code_weights.model_dump() if payload.code_weights else None,
    )

    try:
        if detection_service is None:
            logger.error("Detection requested but orchestration service is unavailable")
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Detection orchestration service is not available",
            )
        job = await detection_service.start_detection(
            payload.assignment_id,
            payload.force,
            text_weights=payload.text_weights.model_dump() if payload.text_weights else None,
            code_weights=payload.code_weights.model_dump() if payload.code_weights else None,
        )
        if not job.get("reused"):
            logger.info("Queued background detection | job_id=%s assignment_id=%s", job["job_id"], payload.assignment_id)
            background_tasks.add_task(
                detection_service.run_detection_job,
                job["job_id"],
                payload.assignment_id,
            )
        else:
            logger.info("Reusing existing detection result | job_id=%s assignment_id=%s", job.get("job_id"), payload.assignment_id)
        return {"message": "Detection started", "data": job}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Detection start failed | assignment_id=%s", payload.assignment_id)
        raise HTTPException(status_code=500, detail="Detection failed")


@router.get("/jobs/{job_id}", status_code=status.HTTP_200_OK)
async def get_detection_job(
    job_id: str,
    credentials: HTTPAuthorizationCredentials = Depends(_require_auth_credentials),
) -> dict:
    _require_valid_token(credentials)
    logger.debug("Detection job status poll | job_id=%s", job_id)

    try:
        if detection_service is None:
            logger.error("Job status requested but orchestration service is unavailable")
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Detection orchestration service is not available",
            )
        result = await detection_service.get_detection_job_status(job_id)
        if not result:
            logger.warning("Detection job not found | job_id=%s", job_id)
            raise HTTPException(status_code=404, detail="Detection job not found")
        return {"message": "Detection job retrieved", "data": result}
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to retrieve detection job | job_id=%s", job_id)
        raise HTTPException(status_code=500, detail="Failed to retrieve detection job")


__all__ = ["router", "PlagiarismConfig", "PlagiarismDetector"]
