from __future__ import annotations

import base64
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ...services.assignment_service import AssignmentService
from ...services.auth_service import AuthService
from ...services.class_service import ClassService
from ...services.report_service import ReportService

logger = logging.getLogger(__name__)

router = APIRouter()
report_service = ReportService()
assignment_service = AssignmentService()
class_service = ClassService()
auth_service = AuthService()
bearer_scheme = HTTPBearer(auto_error=False)


def _require_auth_credentials(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> HTTPAuthorizationCredentials:
    if credentials is None:
        logger.warning("Reports endpoint called without credentials")
        raise HTTPException(status_code=401, detail="Not authenticated")
    return credentials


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


@router.get("/reports/student/{student_report_id}", status_code=status.HTTP_200_OK)
async def get_student_report_by_id(
    student_report_id: str,
    credentials: HTTPAuthorizationCredentials = Depends(_require_auth_credentials),
) -> dict:
    """Get individual student report using only student_report_id."""
    requester_id, role = await _get_requester_context(credentials)
    include_unpublished = role in {"teacher", "admin"}
    logger.info(
        "Student report requested | id=%s user_id=%s role=%s include_unpublished=%s",
        student_report_id, requester_id, role, include_unpublished,
    )
    entry = await report_service.get_student_report_entry_by_id(
        student_report_id,
        include_unpublished=include_unpublished,
    )

    # Backward-compatible fallback: students may pass report_id instead of student_report_id.
    if not entry and role == "student":
        logger.debug("Student report: falling back to report_id lookup | id=%s", student_report_id)
        entry = await report_service.get_student_report_entry_for_student(
            report_id=student_report_id,
            student_id=requester_id,
            include_unpublished=include_unpublished,
        )

    if not entry:
        detail = "Student report entry not found"
        if not include_unpublished:
            detail = "Student report entry not found or report is not published"
        logger.warning("Student report not available | id=%s user_id=%s role=%s", student_report_id, requester_id, role)
        raise HTTPException(status_code=404, detail=detail)
    return {"message": "Student report entry retrieved", "data": entry}


@router.get("/assignments/{assignment_id}/reports", status_code=status.HTTP_200_OK)
async def list_assignment_reports(assignment_id: str) -> dict:
    reports = await report_service.list_assignment_reports(assignment_id)
    logger.debug("Listed reports | assignment_id=%s", assignment_id)
    return {"message": "Reports retrieved", "data": reports}


@router.post(
    "/assignments/{assignment_id}/reports/publish", status_code=status.HTTP_200_OK
)
async def publish_assignment_reports(
    assignment_id: str,
    credentials: HTTPAuthorizationCredentials = Depends(_require_auth_credentials),
) -> dict:
    requester_id, role = await _get_requester_context(credentials)
    logger.info("Publish reports request | assignment_id=%s user_id=%s role=%s", assignment_id, requester_id, role)
    if role not in {"teacher", "admin"}:
        logger.warning("Publish reports denied | user_id=%s role=%s", requester_id, role)
        raise HTTPException(
            status_code=403,
            detail="Only teacher or admin can publish reports",
        )

    assignment = await assignment_service.get_assignment(assignment_id)
    if not assignment:
        logger.warning("Publish reports: assignment not found | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Assignment not found")

    class_doc = await class_service.get_class(assignment.get("class_id", ""))
    if not class_doc:
        logger.warning("Publish reports: class not found | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Class not found")

    if role == "teacher" and class_doc.get("teacher_id") != requester_id:
        logger.warning("Publish reports denied (not class owner) | user_id=%s assignment_id=%s", requester_id, assignment_id)
        raise HTTPException(
            status_code=403,
            detail="Not authorized to publish reports for this assignment",
        )

    publish_result = await report_service.publish_latest_assignment_report(
        assignment_id
    )
    if not publish_result:
        logger.warning("Publish reports: no report exists | assignment_id=%s", assignment_id)
        raise HTTPException(
            status_code=404, detail="No report found for this assignment"
        )
    logger.info("Reports published | assignment_id=%s by user_id=%s", assignment_id, requester_id)

    return {
        "message": "Reports published for students",
        "data": publish_result,
    }


async def _require_assignment_teacher(
    assignment_id: str,
    credentials: HTTPAuthorizationCredentials,
) -> tuple[str, str]:
    requester_id, role = await _get_requester_context(credentials)
    if role not in {"teacher", "admin"}:
        logger.warning("Report access denied | user_id=%s role=%s assignment_id=%s", requester_id, role, assignment_id)
        raise HTTPException(
            status_code=403,
            detail="Only teacher or admin can access reports",
        )

    assignment = await assignment_service.get_assignment(assignment_id)
    if not assignment:
        logger.warning("Report access: assignment not found | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Assignment not found")

    class_doc = await class_service.get_class(assignment.get("class_id", ""))
    if not class_doc:
        logger.warning("Report access: class not found | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Class not found")

    if role == "teacher" and class_doc.get("teacher_id") != requester_id:
        logger.warning("Report access denied (not class owner) | user_id=%s assignment_id=%s", requester_id, assignment_id)
        raise HTTPException(
            status_code=403,
            detail="Not authorized to access reports for this assignment",
        )

    return requester_id, role


@router.get(
    "/assignments/{assignment_id}/reports/history", status_code=status.HTTP_200_OK
)
async def get_report_history(
    assignment_id: str,
    credentials: HTTPAuthorizationCredentials = Depends(_require_auth_credentials),
) -> dict:
    await _require_assignment_teacher(assignment_id, credentials)
    return {
        "message": "Report history retrieved",
        "data": await report_service.list_report_history(assignment_id),
    }


@router.get(
    "/assignments/{assignment_id}/reports/{report_id}", status_code=status.HTTP_200_OK
)
async def get_single_report(
    assignment_id: str,
    report_id: str,
    credentials: HTTPAuthorizationCredentials = Depends(_require_auth_credentials),
) -> dict:
    await _require_assignment_teacher(assignment_id, credentials)
    logger.info("Report requested | assignment_id=%s report_id=%s", assignment_id, report_id)
    formatted = await report_service.get_formatted_report(assignment_id, report_id)
    if not formatted:
        logger.warning("Report not found | assignment_id=%s report_id=%s", assignment_id, report_id)
        raise HTTPException(status_code=404, detail="Report not found")
    return {"message": "Report retrieved", "data": formatted}


@router.get("/{report_id}/matches", status_code=status.HTTP_200_OK)
async def get_report_matches(report_id: str) -> dict:
    result = await report_service.get_report_matches(report_id)
    if not result:
        logger.warning("Report matches not found | report_id=%s", report_id)
        raise HTTPException(status_code=404, detail="Report not found")
    return {"message": "Matches retrieved", "data": result}
