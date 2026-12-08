from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import Annotated
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ...services.auth_service import AuthService
from ...services.assignment_service import AssignmentService
from ...services.class_service import ClassService
from ...services.document_management_service import DocumentManagementService
from ...services.submission_service import SubmissionService
from ...storage.docx_parser import (
    CorruptedFileError,
    EmptyFileError,
    FileParseError,
    UnsupportedFileTypeError,
)
from ...storage.structured_extractor import extract_structured, validate_pdf_text_layer

logger = logging.getLogger(__name__)

router = APIRouter()
submission_service = SubmissionService()
auth_service = AuthService()
assignment_service = AssignmentService()
class_service = ClassService()
document_service = DocumentManagementService()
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


@router.post("/assignments/{assignment_id}/submit", status_code=status.HTTP_201_CREATED)
async def submit_assignment(
    assignment_id: str,
    file: Annotated[UploadFile, File(...)],
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    token_payload = _decode_token_payload(credentials)
    student_id = token_payload.get("user_id") or token_payload.get("sub")
    if not student_id:
        raise HTTPException(status_code=401, detail="Invalid token")

    logger.info(
        "Submission received | assignment_id=%s student_id=%s file=%r content_type=%s",
        assignment_id, student_id, file.filename, file.content_type,
    )
    assignment = await assignment_service.get_assignment(assignment_id)
    if not assignment:
        logger.warning("Submit: assignment not found | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Assignment not found")

    class_doc = await class_service.get_class(assignment.get("class_id", ""))
    if not class_doc:
        logger.warning("Submit: class not found | assignment_id=%s", assignment_id)
        raise HTTPException(status_code=404, detail="Class not found")

    if student_id not in class_doc.get("students", []):
        logger.warning("Submit denied (not enrolled) | student_id=%s class_id=%s", student_id, class_doc.get("class_id"))
        raise HTTPException(
            status_code=403,
            detail="You have to first join class then can submit the assignment",
        )

    due_date_raw = assignment.get("due_date")
    if due_date_raw:
        try:
            due_date_str = str(due_date_raw).strip()
            # Support both date-only and datetime formats.
            if len(due_date_str) == 10:
                due_dt = datetime.fromisoformat(due_date_str + "T23:59:59")
            else:
                due_dt = datetime.fromisoformat(due_date_str.replace("Z", "+00:00"))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=timezone.utc)

            if datetime.now(timezone.utc) > due_dt.astimezone(timezone.utc):
                logger.warning(
                    "Submit denied (deadline passed) | assignment_id=%s student_id=%s due=%s",
                    assignment_id, student_id, due_dt.isoformat(),
                )
                raise HTTPException(
                    status_code=403,
                    detail="Submission deadline has passed",
                )
        except ValueError:
            logger.error("Assignment has unparseable due_date=%r | assignment_id=%s", due_date_raw, assignment_id)
            raise HTTPException(status_code=400, detail="Invalid assignment due_date format")

    try:
        file_content = await file.read()
        if not file_content:
            logger.warning("Submit: empty file | student_id=%s filename=%r", student_id, file.filename)
            raise HTTPException(status_code=400, detail="Submission file is required")
        logger.debug("Submission file read | size_bytes=%d", len(file_content))

        # Jupyter notebooks and PDFs: reject a corrupt/empty file up front
        # with a clear message instead of letting it silently drop out of
        # detection later. Every other file type goes through exactly the
        # same path as before.
        suffix = Path(file.filename or "").suffix.lower()
        if suffix == ".pdf":
            # Cheap check (stops at the first page with text): a scanned /
            # image-only PDF has no text layer and OCR is not supported.
            try:
                validate_pdf_text_layer(file_content, file.filename or "document.pdf")
            except (CorruptedFileError, EmptyFileError, UnsupportedFileTypeError, FileParseError) as exc:
                logger.warning(
                    "Submit rejected (unreadable PDF) | assignment_id=%s student_id=%s reason=%s",
                    assignment_id, student_id, exc,
                )
                raise HTTPException(status_code=400, detail=f"Invalid PDF: {exc}")
        if suffix == ".ipynb":
            try:
                extract_structured(file_content, file.filename or "notebook.ipynb")
            except (CorruptedFileError, EmptyFileError, UnsupportedFileTypeError, FileParseError) as exc:
                logger.warning(
                    "Submit rejected (invalid notebook) | assignment_id=%s student_id=%s reason=%s",
                    assignment_id, student_id, exc,
                )
                raise HTTPException(status_code=400, detail=f"Invalid notebook: {exc}")

        doc = await document_service.upload_document(
            filename=file.filename or "submission",
            content_type=file.content_type or "application/octet-stream",
            file_content=file_content,
            owner_id=student_id,
        )

        submission = await submission_service.submit_assignment(
            assignment_id=assignment_id,
            student_id=student_id,
            document_id=doc["id"],
        )
        logger.info(
            "Submission created | submission_id=%s assignment_id=%s student_id=%s document_id=%s",
            submission["id"], assignment_id, student_id, doc["id"],
        )
        return {"message": "Submission created", "data": {"submission_id": submission["id"]}}
    except ValueError as e:
        logger.warning("Submit rejected | assignment_id=%s student_id=%s reason=%s", assignment_id, student_id, e)
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception:
        logger.exception("Submission failed | assignment_id=%s student_id=%s", assignment_id, student_id)
        raise HTTPException(status_code=500, detail="Submission failed")


@router.get("/assignments/{assignment_id}/submissions", status_code=status.HTTP_200_OK)
async def list_submissions(assignment_id: str) -> dict:
    submissions = await submission_service.list_submissions(assignment_id)
    logger.debug("Listed submissions | assignment_id=%s count=%d", assignment_id, len(submissions))
    return {"message": "Submissions retrieved", "data": submissions}


@router.get("/submissions/{submission_id}", status_code=status.HTTP_200_OK)
async def get_submission(submission_id: str) -> dict:
    submission = await submission_service.get_submission(submission_id)
    if not submission:
        logger.warning("Submission not found | submission_id=%s", submission_id)
        raise HTTPException(status_code=404, detail="Submission not found")
    return {"message": "Submission retrieved", "data": submission}


@router.delete("/submissions/{submission_id}", status_code=status.HTTP_200_OK)
async def delete_submission(
    submission_id: str,
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    token_payload = _decode_token_payload(credentials)
    requester_id = token_payload.get("user_id") or token_payload.get("sub")
    if not requester_id:
        raise HTTPException(status_code=401, detail="Invalid token")

    submission = await submission_service.get_submission(submission_id)
    if not submission:
        raise HTTPException(status_code=404, detail="Submission not found")

    # No role-based checks: submission owner can delete only before due date.
    if submission.get("student_id") != requester_id:
        logger.warning("Delete submission denied (not owner) | user_id=%s submission_id=%s", requester_id, submission_id)
        raise HTTPException(status_code=403, detail="Not authorized to delete this submission")

    assignment = await assignment_service.get_assignment(submission.get("assignment_id", ""))
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    due_date_raw = assignment.get("due_date")
    if due_date_raw:
        try:
            due_date_str = str(due_date_raw).strip()
            # Support both date-only and datetime formats.
            if len(due_date_str) == 10:
                due_dt = datetime.fromisoformat(due_date_str + "T23:59:59")
            else:
                due_dt = datetime.fromisoformat(due_date_str.replace("Z", "+00:00"))
            if due_dt.tzinfo is None:
                due_dt = due_dt.replace(tzinfo=timezone.utc)

            if datetime.now(timezone.utc) > due_dt.astimezone(timezone.utc):
                logger.warning("Delete submission denied (past due) | submission_id=%s", submission_id)
                raise HTTPException(
                    status_code=403,
                    detail="Submission can be deleted only before due date",
                )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid assignment due_date format")

    success = await submission_service.delete_submission(submission_id)
    if not success:
        logger.warning("Delete submission: nothing deleted | submission_id=%s", submission_id)
        raise HTTPException(status_code=404, detail="Submission not found")
    logger.info("Submission deleted | submission_id=%s by user_id=%s", submission_id, requester_id)
    return {"message": "Submission deleted", "data": {"submission_id": submission_id}}
