from __future__ import annotations

import hashlib
import logging
from typing import Optional

from ..repositories.detection_repository import DetectionRepository
from ..repositories.report_repository import ReportRepository
from ..repositories.submission_repository import SubmissionRepository

logger = logging.getLogger(__name__)


class ReportService:
    """Report generation and retrieval service."""

    def __init__(self) -> None:
        self.report_repo = ReportRepository()
        self.detection_repo = DetectionRepository()
        self.submission_repo = SubmissionRepository()

    @staticmethod
    def _student_report_id(report_id: str, document_id: str) -> str:
        """Create deterministic student_report_id for a document in a report."""
        return hashlib.md5(f"{report_id}_{document_id}".encode()).hexdigest()[:16]

    @staticmethod
    def _build_student_report_entry(
        report: dict, document_id: str, student_report_id: str
    ) -> dict:
        """Build one student-facing report entry from a report and document id."""
        results = report.get("results", {})
        document_ids = sorted(results.keys())
        _, doc_group, plagiarism_score = results.get(
            document_id, [document_id, {}, 0.0]
        )

        comparisons = []
        for target_doc_id in document_ids:
            if document_id != target_doc_id:
                passages_list, similarity_score = doc_group.get(
                    target_doc_id, [[], 0.0]
                )
                comparisons.append(
                    {
                        "document_id": target_doc_id,
                        "similarity": similarity_score,
                        "matched_passages": len(passages_list),
                    }
                )

        return {
            "student_report_id": student_report_id,
            "report_id": report.get("report_id"),
            "assignment_id": report.get("assignment_id"),
            "document_id": document_id,
            "plagiarism_score": plagiarism_score,
            "comparisons": comparisons,
        }

    def _format_report(self, report: dict) -> dict:
        """Transform each report into matrix format for better readability."""
        results = report.get("results", {})
        code_evidence = report.get("code_evidence", {}) or {}
        matrix = []
        document_ids = sorted(results.keys())

        for doc_id in document_ids:
            doc_id_ref, doc_group, plagiarism_score = results.get(
                doc_id, [doc_id, {}, 0.0]
            )
            doc_code_evidence = code_evidence.get(doc_id, {})

            # Generate deterministic student_report_id from report_id + document_id
            student_report_id = self._student_report_id(
                report.get("report_id", ""), doc_id
            )
            row = {
                "student_report_id": student_report_id,  # ← Persistent ID for this student in this report
                "document_id": doc_id,
                "plagiarism_score": plagiarism_score,
                "comparisons": [],
            }

            for target_doc_id in document_ids:
                if doc_id != target_doc_id:
                    passages_list, similarity_score = doc_group.get(
                        target_doc_id, [[], 0.0]
                    )
                    comparison = {
                        "document_id": target_doc_id,
                        "similarity": similarity_score,
                        "matched_passages": len(passages_list),
                    }
                    # Additive: AST/token breakdown, only present when the
                    # code pipeline produced evidence for this pair.
                    target_code_evidence = doc_code_evidence.get(target_doc_id)
                    if target_code_evidence:
                        comparison["code_evidence"] = target_code_evidence
                    row["comparisons"].append(comparison)

            matrix.append(row)

        return {
            "report_id": report.get("report_id"),
            "assignment_id": report.get("assignment_id"),
            "generated_at": report.get("generated_at"),
            "is_published": bool(report.get("is_published", False)),
            "average_similarity": report.get("average_similarity", 0.0),
            "max_similarity": report.get("max_similarity", 0.0),
            "documents": document_ids,
            "matrix": matrix,
        }

    async def list_assignment_reports(self, assignment_id: str) -> list[dict]:
        """List all reports for an assignment with formatted matrix data."""
        reports = await self.report_repo.list_assignment_reports(assignment_id)
        logger.debug("list_assignment_reports | assignment_id=%s count=%d", assignment_id, len(reports))
        return [self._format_report(report) for report in reports]

    async def list_report_history(self, assignment_id: str) -> list[dict]:
        """List summary history of reports for an assignment."""
        summaries = await self.report_repo.list_report_summaries(assignment_id)
        logger.debug("list_report_history | assignment_id=%s count=%d", assignment_id, len(summaries))
        return [
            {
                "report_id": r.get("report_id"),
                "generated_at": r.get("generated_at"),
                "is_published": bool(r.get("is_published", False)),
                "average_similarity": r.get("average_similarity", 0.0),
                "max_similarity": r.get("max_similarity", 0.0),
                "document_count": r.get("document_count"),
                "submission_count": r.get("submission_count"),
            }
            for r in summaries
        ]

    async def get_formatted_report(
        self, assignment_id: str, report_id: str
    ) -> dict | None:
        """Get formatted report for an assignment and report id, including is_latest flag."""
        report = await self.report_repo.get_report_by_id(report_id)
        if not report:
            logger.warning("get_formatted_report: report not found | report_id=%s", report_id)
            return None
        if report.get("assignment_id") != assignment_id:
            logger.warning(
                "get_formatted_report: report/assignment mismatch | report_id=%s expected_assignment=%s actual=%s",
                report_id, assignment_id, report.get("assignment_id"),
            )
            return None
        formatted = self._format_report(report)
        latest = await self.report_repo.get_latest_report_meta(assignment_id)
        formatted["is_latest"] = bool(
            latest and latest.get("report_id") == report.get("report_id")
        )
        return formatted

    async def get_student_report_entry_by_id(
        self,
        student_report_id: str,
        include_unpublished: bool = False,
    ) -> Optional[dict]:
        """Get one student report entry using only student_report_id."""
        reports = await self.report_repo.list_all_reports()
        logger.debug(
            "Searching %d report(s) for student_report_id=%s include_unpublished=%s",
            len(reports), student_report_id, include_unpublished,
        )

        for report in reports:
            if not include_unpublished and not report.get("is_published", False):
                continue

            results = report.get("results", {})
            document_ids = sorted(results.keys())

            for document_id in document_ids:
                expected_id = self._student_report_id(
                    report.get("report_id", ""), document_id
                )
                if expected_id != student_report_id:
                    continue
                logger.debug(
                    "Student report matched | report_id=%s document_id=%s",
                    report.get("report_id"), document_id,
                )
                return self._build_student_report_entry(
                    report=report,
                    document_id=document_id,
                    student_report_id=student_report_id,
                )

        logger.info("No report entry matches student_report_id=%s", student_report_id)
        return None

    async def get_student_report_entry_for_student(
        self,
        report_id: str,
        student_id: str,
        include_unpublished: bool = False,
    ) -> Optional[dict]:
        """Resolve a student's entry when caller passes report_id instead of student_report_id."""
        report = await self.report_repo.get_report_by_id(report_id)
        if not report:
            logger.debug("Student report lookup: report not found | report_id=%s", report_id)
            return None

        if not include_unpublished and not report.get("is_published", False):
            logger.info("Student report lookup blocked: report not published | report_id=%s student_id=%s", report_id, student_id)
            return None

        assignment_id = report.get("assignment_id")
        if not assignment_id:
            logger.warning("Report has no assignment_id | report_id=%s", report_id)
            return None

        submission = await self.submission_repo.get_student_submission(
            assignment_id,
            student_id,
        )
        if not submission:
            logger.info("Student has no submission | assignment_id=%s student_id=%s", assignment_id, student_id)
            return None

        document_id = submission.get("document_id")
        results = report.get("results", {})
        if not document_id or document_id not in results:
            logger.warning(
                "Student's document missing from report | report_id=%s student_id=%s document_id=%s",
                report_id, student_id, document_id,
            )
            return None

        resolved_student_report_id = self._student_report_id(
            report.get("report_id", ""),
            document_id,
        )
        return self._build_student_report_entry(
            report=report,
            document_id=document_id,
            student_report_id=resolved_student_report_id,
        )

    async def publish_latest_assignment_report(
        self, assignment_id: str
    ) -> Optional[dict]:
        """Publish latest report and map generated student reports to student submissions."""
        logger.info("Publishing latest report | assignment_id=%s", assignment_id)
        report = await self.report_repo.publish_latest_report(assignment_id)
        if not report:
            logger.warning("Nothing to publish | assignment_id=%s", assignment_id)
            return None

        results = report.get("results", {})
        submissions = await self.submission_repo.list_assignment_submissions(
            assignment_id
        )
        dispatched_reports = []

        for submission in submissions:
            document_id = submission.get("document_id")
            if not document_id or document_id not in results:
                logger.warning(
                    "Submission skipped at publish (document not in results) | submission_id=%s document_id=%s",
                    submission.get("id"), document_id,
                )
                continue

            dispatched_reports.append(
                {
                    "student_id": submission.get("student_id"),
                    "submission_id": submission.get("id"),
                    "student_report_id": self._student_report_id(
                        report.get("report_id", ""), document_id
                    ),
                }
            )

        logger.info(
            "Report published | report_id=%s assignment_id=%s dispatched=%d of %d submissions",
            report.get("report_id"), assignment_id, len(dispatched_reports), len(submissions),
        )
        return {
            "report_id": report.get("report_id"),
            "assignment_id": assignment_id,
            "is_published": True,
            "published_at": report.get("published_at"),
            "dispatched_reports": dispatched_reports,
            "dispatched_count": len(dispatched_reports),
        }

    async def get_report_matches(self, report_id: str) -> Optional[dict]:
        """Get all plagiarism matches from a report with full passage details."""
        report = await self.report_repo.get_report_by_id(report_id)

        if not report:
            logger.warning("get_report_matches: report not found | report_id=%s", report_id)
            return None

        results = report.get("results", {})
        matches = []

        for doc_id, (_, doc_group, plagiarism_score) in results.items():
            for target_doc_id, (passages_list, similarity_score) in doc_group.items():
                if passages_list:  # Only include if there are actual matches
                    match = {
                        "source_document_id": doc_id,
                        "target_document_id": target_doc_id,
                        "similarity": similarity_score,
                        "plagiarism_score": plagiarism_score,
                        "passages": passages_list,
                    }
                    matches.append(match)

        logger.debug("get_report_matches | report_id=%s matches=%d", report_id, len(matches))
        return {
            "report_id": report.get("report_id"),
            "assignment_id": report.get("assignment_id"),
            "total_matches": len(matches),
            "matches": matches,
        }

    async def create_report(
        self,
        assignment_id: str,
        results: dict,
        average_similarity: float = 0.0,
        max_similarity: float = 0.0,
        input_fingerprint: str | None = None,
        submission_count: int | None = None,
        document_count: int | None = None,
        code_evidence: dict | None = None,
    ) -> dict:
        """Create a new report."""
        logger.info(
            "Creating report | assignment_id=%s documents=%s submissions=%s avg=%.2f max=%.2f has_code_evidence=%s",
            assignment_id, document_count, submission_count, average_similarity, max_similarity, bool(code_evidence),
        )
        return await self.report_repo.create_report(
            assignment_id=assignment_id,
            results=results,
            average_similarity=average_similarity,
            max_similarity=max_similarity,
            input_fingerprint=input_fingerprint,
            submission_count=submission_count,
            document_count=document_count,
            code_evidence=code_evidence,
        )
