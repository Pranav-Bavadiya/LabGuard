from __future__ import annotations

import base64
import json
import logging

from fastapi import APIRouter, HTTPException, status, Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ...services.cluster_service import ClusteringService

logger = logging.getLogger(__name__)

router = APIRouter()
clustering_service = ClusteringService()
bearer_scheme = HTTPBearer()


@router.get("/assignments/{assignment_id}/clusters", status_code=status.HTTP_200_OK)
async def get_assignment_clusters(
    assignment_id: str,
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    try:
        payload_segment = credentials.credentials.split(".")[1]
        payload_segment += "=" * (-len(payload_segment) % 4)
        token_payload = json.loads(base64.urlsafe_b64decode(payload_segment).decode("utf-8"))
    except (IndexError, ValueError, json.JSONDecodeError):
        logger.warning("Clusters: malformed token")
        raise HTTPException(status_code=401, detail="Invalid token")

    if not token_payload.get("user_id") and not token_payload.get("sub"):
        logger.warning("Clusters: token has no user id")
        raise HTTPException(status_code=401, detail="Invalid token")

    if not assignment_id or not assignment_id.strip():
        logger.warning("Clusters: empty assignment_id")
        raise HTTPException(status_code=400, detail="Assignment ID is required")

    try:
        logger.info("Clusters requested | assignment_id=%s", assignment_id)
        result = await clustering_service.get_assignment_clusters(assignment_id)
        return {"message": "Clusters retrieved", "data": result}
    except Exception:
        logger.exception("Failed to retrieve clusters | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=500, detail="Failed to retrieve clusters")
