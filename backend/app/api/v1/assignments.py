from __future__ import annotations

import base64
import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ...services.auth_service import AuthService
from ...services.assignment_service import AssignmentService
from ...services.class_service import ClassService

logger = logging.getLogger(__name__)

router = APIRouter()
assignment_service = AssignmentService()
auth_service = AuthService()
class_service = ClassService()
bearer_scheme = HTTPBearer()


def _decode_token_payload(credentials: HTTPAuthorizationCredentials) -> dict:
    try:
        payload_segment = credentials.credentials.split(".")[1]
        payload_segment += "=" * (-len(payload_segment) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_segment).decode("utf-8"))
    except (IndexError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail="Invalid token") from exc


async def _get_requester_context(
    credentials: HTTPAuthorizationCredentials,
) -> tuple[str, str]:
    token_payload = _decode_token_payload(credentials)
    requester_id = token_payload.get("user_id") or token_payload.get("sub")
    role = token_payload.get("role")
    if not requester_id:
        raise HTTPException(status_code=401, detail="Invalid token")

    if not role:
        requester = await auth_service.get_user(requester_id)
        role = requester.get("role") if requester else None
    if not role:
        raise HTTPException(status_code=401, detail="Invalid token")

    return requester_id, role


@router.post("/classes/{class_id}/assignments", status_code=status.HTTP_201_CREATED)
async def create_assignment(
    class_id: str,
    file: Annotated[UploadFile, File(...)],
    description: Annotated[str | None, Form()] = None,
    due_date: Annotated[str | None, Form()] = None,
    plagiarism_threshold: Annotated[int, Form()] = 0,
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    requester_id, role = await _get_requester_context(credentials)

    logger.info(
        "Create assignment request | class_id=%s user_id=%s file=%r content_type=%s threshold=%s due=%s",
        class_id, requester_id, file.filename, file.content_type, plagiarism_threshold, due_date,
    )
    if role not in {"teacher", "admin"}:
        logger.warning("Create assignment denied | user_id=%s role=%s", requester_id, role)
        raise HTTPException(
            status_code=403, detail="Only teacher can upload assignments"
        )

    class_doc = await class_service.get_class(class_id)
    if not class_doc:
        logger.warning("Create assignment: class not found | class_id=%s", class_id)
        raise HTTPException(status_code=404, detail="Class not found")

    if role == "teacher" and class_doc.get("teacher_id") != requester_id:
        logger.warning("Create assignment denied (not class owner) | user_id=%s class_id=%s", requester_id, class_id)
        raise HTTPException(
            status_code=403, detail="Not authorized to upload assignment for this class"
        )

    if not (0 <= plagiarism_threshold <= 100):
        logger.warning("Create assignment: bad threshold=%s", plagiarism_threshold)
        raise HTTPException(
            status_code=400, detail="plagiarism_threshold must be between 0 and 100"
        )

    try:
        content = await file.read()
        logger.debug("Assignment file read | filename=%r size_bytes=%d", file.filename, len(content))
        assignment = await assignment_service.create_assignment(
            class_id=class_id,
            filename=file.filename or "assignment",
            content_type=file.content_type or "application/octet-stream",
            file_content=content,
            teacher_id=requester_id,
            description=description,
            due_date=due_date,
            plagiarism_threshold=plagiarism_threshold,
        )
        logger.info("Assignment created | assignment_id=%s class_id=%s", assignment["assignment_id"], class_id)
        return {
            "message": "Assignment created",
            "data": {"assignment_id": assignment["assignment_id"]},
        }
    except ValueError as e:
        logger.warning("Create assignment rejected | class_id=%s reason=%s", class_id, e)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Create assignment failed | class_id=%s", class_id)
        raise HTTPException(status_code=500, detail="Failed to create assignment")


@router.get("/classes/{class_id}/assignments", status_code=status.HTTP_200_OK)
async def list_assignments(class_id: str) -> dict:
    assignments = await assignment_service.list_assignments(class_id)
    logger.debug("Listed assignments | class_id=%s count=%d", class_id, len(assignments))
    return {"message": "Assignments retrieved", "data": assignments}


@router.get("/assignments/{assignment_id}", status_code=status.HTTP_200_OK)
async def get_assignment(assignment_id: str) -> dict:
    assignment = await assignment_service.get_assignment(assignment_id)
    if not assignment:
        logger.warning("Assignment not found | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Assignment not found")
    return {"message": "Assignment retrieved", "data": assignment}


@router.delete("/assignments/{assignment_id}", status_code=status.HTTP_200_OK)
async def delete_assignment(
    assignment_id: str,
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    requester_id, role = await _get_requester_context(credentials)
    if role not in {"teacher", "admin"}:
        logger.warning("Delete assignment denied | user_id=%s role=%s", requester_id, role)
        raise HTTPException(
            status_code=403, detail="Only teacher can delete assignments"
        )

    assignment = await assignment_service.get_assignment(assignment_id)
    if not assignment:
        logger.warning("Delete assignment: not found | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Assignment not found")

    success = await assignment_service.delete_assignment(assignment_id)
    if not success:
        logger.warning("Delete assignment: nothing deleted | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Assignment not found")
    logger.info("Assignment deleted | assignment_id=%s by user_id=%s", assignment_id, requester_id)
    return {"message": "Assignment deleted", "data": {"assignment_id": assignment_id}}
