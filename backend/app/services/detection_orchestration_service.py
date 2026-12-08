from __future__ import annotations

import functools
import hashlib
import logging
import time
from datetime import datetime, timezone

import anyio.to_thread

from ..repositories.submission_repository import SubmissionRepository
from ..services.document_service import Document
from ..services.document_management_service import DocumentManagementService
from ..services.detection_service import PlagiarismDetector, PlagiarismConfig
from ..repositories.report_repository import ReportRepository
from ..repositories.detection_repository import DetectionRepository
from ..storage.docx_parser import DocumentParser, get_parser
from ..storage.structured_extractor import extract_structured
from ..storage.docx_parser import (
    CorruptedFileError,
    EmptyFileError,
    FileParseError,
    UnsupportedFileTypeError,
)
from ..plagiarism.common.models import SegmentedDocument
from ..plagiarism.common.segmentation import segment_document
from ..plagiarism.orchestration.pipeline import unify_results
from ..zipsubmission.zip_extractor import looks_like_zip, extract_zip_submission, ZipValidationError
from ..zipsubmission.zip_orchestration import ZipSubmissionInput, run_zip_aware_detection
from ..services.progress_estimation_service import (
    estimate_processing_seconds,
    total_eligible_tokens,
)
from ..repositories.assignment_repository import AssignmentRepository

logger = logging.getLogger(__name__)

# Bump this whenever detection logic or settings change so old reports stop being reused
DETECTION_VERSION = "3"  # v3: adds ZIP submissions, configurable weights, threshold, progress estimation


def _text_weights_to_config(text_weights: dict | None) -> PlagiarismConfig:
    """Build a PlagiarismConfig from the professor-selected percentage
    weights (ZIP-submission spec Part 6.1/6.4). ``None`` keeps the
    pre-existing hardcoded defaults untouched."""
    if not text_weights:
        return PlagiarismConfig()
    # Fallbacks match the Pydantic ``TextWeights`` schema's own recommended
    # defaults (Part 6.1: GST/POS/Style = 50/30/20) so a partial dict never
    # silently drifts from what the frontend would have sent by default.
    gst = text_weights.get("gst_coverage", 50)
    pos = text_weights.get("pos_similarity", 30)
    style = text_weights.get("style_divergence", 20)
    total = gst + pos + style
    if total <= 0:
        return PlagiarismConfig()
    return PlagiarismConfig(
        gst_weight=gst / total, pos_weight=pos / total, style_weight=style / total
    )


def _apply_legacy_text_limits(text: str) -> str:
    """Apply ``DocumentParser.parse``'s own min/max content rules to text
    obtained without calling it (so every text source is held to the same
    rules the legacy parser enforces)."""
    if len(text) < DocumentParser.MIN_CONTENT_LENGTH:
        return ""
    return text[: DocumentParser.MAX_CONTENT_LENGTH]


def _code_weights_to_fractions(code_weights: dict | None) -> tuple[float, float]:
    """Convert the professor-selected ASTScore/TokenScore percentage
    weights into the fractional (ast_weight, token_weight) pair the code
    pipeline consumes. ``None`` keeps the pre-existing 0.5/0.5 default."""
    if not code_weights:
        return 0.5, 0.5
    # Fallbacks match the Pydantic ``CodeWeights`` schema's own recommended
    # defaults (Part 6.1: AST/Token = 60/40) for the same reason as above.
    ast_score = code_weights.get("ast_score", 60)
    token_score = code_weights.get("token_score", 40)
    total = ast_score + token_score
    if total <= 0:
        return 0.5, 0.5
    return ast_score / total, token_score / total


class DetectionOrchestrationService:
    """Orchestrate plagiarism detection pipeline for assignments."""

    def __init__(self) -> None:
        self.submission_repo = SubmissionRepository()
        self.report_repo = ReportRepository()
        self.detection_repo = DetectionRepository()
        self.document_service = DocumentManagementService()
        self.assignment_repo = AssignmentRepository()
        self.detector = PlagiarismDetector(PlagiarismConfig())

    @staticmethod
    def _fingerprint(
        submissions: list[dict],
        text_weights: dict | None = None,
        code_weights: dict | None = None,
    ) -> str:
        doc_ids = sorted(
            str(s["document_id"]) for s in submissions if s.get("document_id")
        )
        # Weights are part of the fingerprint (Part 6.4: changing weights
        # must never silently reuse an earlier execution's cached report
        # under ``force=False``).
        weights_part = f"{sorted((text_weights or {}).items())}|{sorted((code_weights or {}).items())}"
        return hashlib.sha256(
            (f"{'|'.join(doc_ids)}||{DETECTION_VERSION}||{weights_part}").encode("utf-8")
        ).hexdigest()

    async def _load_submission(
        self,
        sub: dict,
        binary_content: bytes | None = None,
        metadata: dict | None = None,
    ) -> tuple[Document | None, SegmentedDocument | None]:
        """Load and segment one submission's single uploaded file.

        Returns ``(document, segmented)`` where ``document`` always carries
        the text content for the EXISTING text pipeline (empty string for a
        code-only file) and ``segmented`` carries the text/code segments for
        the code pipeline. Returns ``(None, None)`` only when the file could
        not be loaded/extracted at all (hard failure, same as the previous
        behavior of skipping the submission).

        ``binary_content``/``metadata`` may be passed in when the caller has
        already fetched them, so a file is read from GridFS once per
        detection run. The file is extracted ONCE (``extract_structured``)
        and that result feeds segmentation and, for PDFs, the text pipeline.

        Text-only regression guarantee (Part 4 / Part 16.5): for a
        submission with no code segments, the text pipeline receives exactly
        what ``DocumentParser.parse`` returns -- either by calling that same
        parser on the bytes already in hand (TXT/DOCX), or, for PDFs, the
        identical string reconstructed from the single extraction pass.
        """
        document_id = sub["document_id"]
        filename_label = f"submission_{sub.get('student_id', 'unknown')}"

        if metadata is None:
            metadata = await self.document_service.get_document(document_id)
        if not metadata:
            logger.warning("Load submission: document metadata missing | document_id=%s student_id=%s", document_id, sub.get("student_id"))
            return None, None

        if binary_content is None:
            binary_content = await self.document_service.get_document_binary_content(document_id)
        if not binary_content:
            logger.warning("Load submission: document bytes missing | document_id=%s student_id=%s", document_id, sub.get("student_id"))
            return None, None

        real_filename = metadata.get("filename") or filename_label

        try:
            extraction = extract_structured(binary_content, real_filename, document_id)
        except (CorruptedFileError, EmptyFileError, UnsupportedFileTypeError, FileParseError) as exc:
            logger.warning(
                "Structured extraction failed for document %s (%s): %s",
                document_id, real_filename, exc,
            )
            return None, None

        kind = extraction.detected_file_type
        if kind == "other" and b"\x00" in binary_content[:8192]:
            logger.warning(
                "Load submission: unsupported binary file skipped | document_id=%s filename=%r",
                document_id, real_filename,
            )
            return None, None

        segmented = segment_document(extraction, document_id)
        logger.debug(
            "Submission segmented | document_id=%s filename=%r kind=%s bytes=%d text_segments=%d code_segments=%d",
            document_id, real_filename, kind, len(binary_content),
            len(segmented.text_segments()), len(segmented.code_segments()),
        )

        if segmented.has_code:
            # Code file, notebook with code cells, or PDF with code regions:
            # only the text segments (normalized the same way the existing
            # parser normalizes prose) go to the text pipeline; the code
            # segments go to the code pipeline.
            joined_text = "\n\n".join(
                s.content for s in segmented.text_segments() if s.content.strip()
            )
            text_content = DocumentParser._normalize_text(joined_text) if joined_text else ""
        elif kind == "pdf" and extraction.normalized_text is not None:
            # Text-only PDF: the exact legacy-parser string, built from the
            # same pdfplumber pass instead of parsing the PDF a second time.
            text_content = _apply_legacy_text_limits(extraction.normalized_text)
        elif kind in {"notebook", "markdown", "other"}:
            # Markdown-only notebook, Markdown, or other plain-text formats:
            # the legacy parser cannot read these, so use the extractor's
            # own text, normalized the same way as prose. (Previously a
            # text-only .md submission was silently dropped here.)
            text_content = (
                _apply_legacy_text_limits(DocumentParser._normalize_text(extraction.full_text))
                if extraction.full_text else ""
            )
        else:
            # TXT / DOCX: the existing legacy parser, run on the bytes
            # already in hand (same singleton ``get_document_content`` uses),
            # so text-only results never change and GridFS isn't re-read.
            try:
                text_content = get_parser().parse(binary_content, real_filename)
            except (CorruptedFileError, EmptyFileError, UnsupportedFileTypeError, FileParseError) as exc:
                logger.warning(
                    "Legacy text extraction failed for document %s: %s", document_id, exc
                )
                text_content = ""

        if not text_content and not segmented.has_code:
            logger.warning("Load submission: no analysable content | document_id=%s filename=%r", document_id, real_filename)
            return None, None

        doc = Document(id=document_id, filename=filename_label, content=text_content or "")
        return doc, segmented

    async def start_detection(
        self,
        assignment_id: str,
        force: bool = False,
        text_weights: dict | None = None,
        code_weights: dict | None = None,
    ) -> dict:
        """Create a detection job that can be processed in the background, or reuse existing report.

        ``text_weights``/``code_weights`` are the professor-selected,
        execution-specific parameter weights (Part 6); they apply only to
        THIS execution (never a stored default) and are persisted on the
        job document so the background task -- which only receives
        ``job_id`` -- can read them back.
        """
        submissions = await self.submission_repo.list_assignment_submissions(assignment_id)
        logger.info(
            "start_detection | assignment_id=%s force=%s submissions=%d",
            assignment_id, force, len(submissions),
        )
        if not force and len(submissions) >= 2:
            latest = await self.report_repo.get_latest_report_meta(assignment_id)
            if latest and latest.get("input_fingerprint") == self._fingerprint(
                submissions, text_weights, code_weights
            ):
                logger.info(
                    "Input unchanged since report %s; reusing it (pass force=true to re-run) | assignment_id=%s",
                    latest.get("report_id"), assignment_id,
                )
                job = await self.detection_repo.create_detection_job(
                    assignment_id, "completed", text_weights=text_weights, code_weights=code_weights
                )
                await self.detection_repo.update_detection_job(job["id"], "completed", latest["report_id"])
                return {
                    "job_id": job["id"],
                    "assignment_id": assignment_id,
                    "status": "completed",
                    "report_id": latest["report_id"],
                    "reused": True,
                    "generated_at": latest.get("generated_at"),
                }

        job = await self.detection_repo.create_detection_job(
            assignment_id, "starting", text_weights=text_weights, code_weights=code_weights
        )
        logger.info("Detection job created | job_id=%s assignment_id=%s", job["id"], assignment_id)
        return {
            "job_id": job["id"],
            "assignment_id": assignment_id,
            "status": "starting",
            "reused": False,
        }

    async def run_detection_job(self, job_id: str, assignment_id: str) -> None:
        """Run plagiarism detection for an existing background job.

        Weights were stored on the job document by ``start_detection``
        (the background-task scheduler only forwards ``job_id`` and
        ``assignment_id``), so they're read back here.
        """
        _job_start = time.perf_counter()
        logger.info("Background detection job starting | job_id=%s assignment_id=%s", job_id, assignment_id)
        try:
            job = await self.detection_repo.get_detection_job(job_id)
            if not job:
                logger.error("Detection job record not found when starting | job_id=%s", job_id)
            text_weights = (job or {}).get("text_weights")
            code_weights = (job or {}).get("code_weights")
            await self.detection_repo.update_detection_job(job_id, "processing")
            await self._process_detection_job(job_id, assignment_id, text_weights, code_weights)
            logger.info(
                "Background detection job finished | job_id=%s assignment_id=%s total_elapsed=%.1f s",
                job_id, assignment_id, time.perf_counter() - _job_start,
            )
        except Exception:
            logger.error(
                "Background detection job FAILED | job_id=%s assignment_id=%s after %.1f s",
                job_id, assignment_id, time.perf_counter() - _job_start,
            )
            await self.detection_repo.update_detection_job(job_id, "failed")
            raise

    async def _process_detection_job(
        self,
        job_id: str,
        assignment_id: str,
        text_weights: dict | None = None,
        code_weights: dict | None = None,
    ) -> dict:
        """Execute detection work and update the existing job record."""
        logger.info(
            "Starting detection for assignment %s (job %s)", assignment_id, job_id
        )

        text_config = _text_weights_to_config(text_weights)
        ast_weight, token_weight = _code_weights_to_fractions(code_weights)
        logger.info(
            "Detection weights | job_id=%s text_weights=%s code_weights=%s -> ast=%.2f token=%.2f",
            job_id, text_weights or "defaults", code_weights or "defaults", ast_weight, token_weight,
        )
        _stage_start = time.perf_counter()

        try:
            # Fetch all submissions for this assignment
            logger.debug("Fetching submissions for assignment %s", assignment_id)
            submissions = await self.submission_repo.list_assignment_submissions(
                assignment_id
            )

            logger.info(
                "Found %d submissions for assignment %s",
                len(submissions),
                assignment_id,
            )

            if len(submissions) < 2:
                # Not enough submissions to compare
                logger.warning(
                    "Assignment %s has only %d submissions (need >= 2). Skipping detection.",
                    assignment_id,
                    len(submissions),
                )
                await self.detection_repo.update_detection_job(job_id, "completed")
                return {
                    "job_id": job_id,
                    "status": "completed",
                    "report_id": None,
                    "message": f"Insufficient submissions ({len(submissions)}). At least 2 required.",
                }

            # Build Document objects (for the existing text pipeline) and
            # SegmentedDocuments (for the new code pipeline) from each
            # submission's single uploaded file. Per Part 3.4 / Part 18
            # rule 21-22: one uploaded file == one parent submission
            # identity throughout, even though it may yield both a text
            # Document and one or more code segments.
            #
            # ZIP submissions (Part 2/3) are detected up front by magic
            # bytes (never by filename/extension) and routed to the
            # SEPARATE zip_orchestration module instead of the normal
            # single-file loader -- the normal path below is left
            # byte-for-byte unchanged for non-ZIP submissions (Part 1/16.5
            # regression guarantee).
            logger.debug(
                "Loading document content for %d submissions", len(submissions)
            )
            started_at = datetime.now(timezone.utc).isoformat()
            await self.detection_repo.set_job_progress_info(
                job_id, stage="loading", started_at=started_at
            )

            documents = []
            segmented_docs: dict[str, SegmentedDocument] = {}
            failed_submissions = 0
            zip_inputs: list[ZipSubmissionInput] = []
            text_token_contents: list[str] = []
            code_token_segments: list[tuple[str, str | None]] = []

            for sub in submissions:
                document_id = sub["document_id"]

                try:
                    binary_content = await self.document_service.get_document_binary_content(
                        document_id
                    )
                except Exception as e:
                    logger.error(
                        "Failed to fetch binary content for submission %s: %s",
                        sub.get("id"), e,
                    )
                    failed_submissions += 1
                    continue

                if binary_content and looks_like_zip(binary_content):
                    metadata = await self.document_service.get_document(document_id)
                    zip_filename = (metadata or {}).get("filename") or (
                        f"submission_{sub.get('student_id', 'unknown')}.zip"
                    )
                    zip_inputs.append(
                        ZipSubmissionInput(
                            submission_id=document_id,
                            student_id=str(sub.get("student_id", "")),
                            zip_filename=zip_filename,
                            zip_content=binary_content,
                        )
                    )
                    # Cheap token estimate for this ZIP's contents (Part 9.1):
                    # reuse the extraction logic to count tokens without
                    # running the full detection pipeline twice.
                    try:
                        extraction_result = extract_zip_submission(
                            binary_content, zip_filename
                        )
                        for extracted in extraction_result.files:
                            try:
                                text_token_contents.append(
                                    extracted.content.decode("utf-8", errors="ignore")
                                )
                            except Exception:
                                pass
                    except ZipValidationError as exc:
                        logger.warning(
                            "ZIP submission %s failed pre-validation during "
                            "token estimation: %s", document_id, exc,
                        )
                    continue

                try:
                    # Reuse the bytes fetched above: one GridFS read and one
                    # extraction per submission per detection run.
                    doc, segmented = await self._load_submission(
                        sub, binary_content=binary_content
                    )
                except Exception as e:
                    logger.error("Failed to load submission %s: %s", sub.get("id"), e)
                    failed_submissions += 1
                    continue

                if doc is None and segmented is None:
                    logger.warning(
                        "No analyzable content for submission %s (document %s). Skipping.",
                        sub.get("id"),
                        document_id,
                    )
                    failed_submissions += 1
                    continue

                # Always include a Document (even with empty text content) so
                # that a code-only submission still gets a results entry from
                # the text pipeline's own doc bookkeeping; unify_results()
                # then supplies its actual score from the code pipeline.
                documents.append(doc)
                text_token_contents.append(doc.content)
                if segmented is not None:
                    segmented_docs[document_id] = segmented
                    for seg in segmented.code_segments():
                        code_token_segments.append((seg.content, seg.language))

            total_loaded = len(documents) + len(zip_inputs)
            logger.info(
                "Successfully loaded %d/%d submissions (%d failed, %d ZIP)",
                total_loaded,
                len(submissions),
                failed_submissions,
                len(zip_inputs),
            )

            if total_loaded < 2:
                logger.error(
                    "Not enough valid documents for comparison (%d). Aborting.",
                    total_loaded,
                )
                await self.detection_repo.update_detection_job(job_id, "failed")
                return {
                    "job_id": job_id,
                    "status": "failed",
                    "message": f"Could not load sufficient documents ({total_loaded}). "
                    f"{failed_submissions} submissions failed to load.",
                }

            # Token-based progress estimation (Part 9): computed once all
            # eligible content is known, before the (potentially slow)
            # detection work begins.
            total_tokens = total_eligible_tokens(text_token_contents, code_token_segments)
            estimated_seconds = estimate_processing_seconds(total_tokens)
            logger.info(
                "Loading stage done in %.1f s | job_id=%s total_tokens=%s estimated_processing=%ss",
                time.perf_counter() - _stage_start, job_id, total_tokens, estimated_seconds,
            )
            await self.detection_repo.set_job_progress_info(
                job_id,
                total_tokens=total_tokens,
                estimated_seconds=estimated_seconds,
                stage="processing",
            )

            # Run detection pipeline for the non-ZIP ("normal") submissions,
            # using a detector built from this execution's configured text
            # weights (Part 6) instead of the fixed ``self.detector``.
            detection_results: dict[str, list] = {}
            code_evidence: dict[str, dict] = {}

            if len(documents) >= 2:
                logger.info("Running plagiarism detection on %d documents", len(documents))
                weighted_detector = PlagiarismDetector(text_config)
                _t = time.perf_counter()
                detection_results = await anyio.to_thread.run_sync(
                    weighted_detector.detect, documents
                )
                logger.info(
                    "Text detection stage took %.1f s | job_id=%s documents=%d",
                    time.perf_counter() - _t, job_id, len(documents),
                )

                if not detection_results:
                    logger.warning("Detection returned empty results")
                    detection_results = {doc.id: [doc.id, {}, 0.0] for doc in documents}

                logger.info(
                    "Text detection completed. Generated results for %d documents",
                    len(detection_results),
                )

                # Run the code (AST + token fingerprint) pipeline exhaustively
                # over every submission's code segments and combine it with
                # the existing text results into one unified results dict of
                # the exact same shape (Part 7 / Part 9), honoring this
                # execution's configured code weights (Part 6). This never
                # mutates detection_results in place -- unify_results()
                # returns a new dict so a bug here can't corrupt the
                # text-only results.
                logger.info(
                    "Running code plagiarism detection on %d segmented documents",
                    len(segmented_docs),
                )
                _t = time.perf_counter()
                try:
                    unify_fn = functools.partial(
                        unify_results, ast_weight=ast_weight, token_weight=token_weight
                    )
                    detection_results, code_evidence = await anyio.to_thread.run_sync(
                        unify_fn, detection_results, segmented_docs
                    )
                    logger.info(
                        "Code detection stage took %.1f s | job_id=%s", time.perf_counter() - _t, job_id
                    )
                except Exception:
                    logger.exception(
                        "Code pipeline failed for assignment %s; falling back to "
                        "text-only results",
                        assignment_id,
                    )
                    code_evidence = {}

            # Run the SEPARATE ZIP-aware orchestration (Parts 2-8) for the
            # ZIP submissions in this batch, if any, and merge its
            # submission-level results into the same results shape.
            zip_aggregation: dict[str, dict] = {}
            if zip_inputs:
                logger.info(
                    "Running ZIP-aware detection on %d ZIP submissions", len(zip_inputs)
                )
                _t = time.perf_counter()
                try:
                    zip_fn = functools.partial(
                        run_zip_aware_detection,
                        ast_weight=ast_weight,
                        token_weight=token_weight,
                        text_config=text_config,
                    )
                    zip_results, zip_aggregation = await anyio.to_thread.run_sync(
                        zip_fn, zip_inputs
                    )
                    detection_results.update(zip_results)
                    logger.info(
                        "ZIP detection stage took %.1f s | job_id=%s submissions=%d",
                        time.perf_counter() - _t, job_id, len(zip_results),
                    )
                except Exception:
                    logger.exception(
                        "ZIP-aware detection failed for assignment %s", assignment_id
                    )

            logger.info(
                "Detection completed. Generated unified results for %d documents",
                len(detection_results),
            )

            # Resolve the assignment-level plagiarism threshold (Part 6.2)
            # so it can be persisted alongside this execution's report.
            assignment = await self.assignment_repo.get_assignment_by_id(assignment_id)
            plagiarism_threshold = (assignment or {}).get("plagiarism_threshold", 0)

            # Save report to database
            logger.debug("Saving detection report to database")
            report = await self.report_repo.create_report(
                assignment_id=assignment_id,
                results=detection_results,
                average_similarity=self._calculate_average_similarity(
                    detection_results
                ),
                max_similarity=self._calculate_max_similarity(detection_results),
                input_fingerprint=self._fingerprint(submissions, text_weights, code_weights),
                submission_count=len(submissions),
                document_count=len(detection_results),
                code_evidence=code_evidence,
                applied_weights={"text_weights": text_weights, "code_weights": code_weights},
                plagiarism_threshold=plagiarism_threshold,
                zip_aggregation=zip_aggregation,
            )

            logger.info(
                "Report saved: report_id=%s, avg_sim=%.2f, max_sim=%.2f",
                report.get("report_id"),
                report.get("average_similarity", 0.0),
                report.get("max_similarity", 0.0),
            )

            # Update job status
            await self.detection_repo.update_detection_job(
                job_id, "completed", report["report_id"]
            )
            await self.detection_repo.set_job_progress_info(job_id, stage="completed")

            logger.info(
                "Detection job %s completed successfully in %.1f s (estimated %ss)",
                job_id, time.perf_counter() - _stage_start, estimated_seconds,
            )

            return {
                "job_id": job_id,
                "report_id": report["report_id"],
                "status": "completed",
                "message": "Detection completed successfully",
            }

        except Exception as e:
            logger.exception("Detection failed for assignment %s: %s", assignment_id, e)
            await self.detection_repo.update_detection_job(job_id, "failed")
            raise e

    async def get_detection_job_status(self, job_id: str) -> dict | None:
        """Get detection job status and associated report id."""
        job = await self.detection_repo.get_detection_job(job_id)
        if not job:
            return None

        return {
            "job_id": job.get("id"),
            "assignment_id": job.get("assignment_id"),
            "status": job.get("status"),
            "report_id": job.get("report_id"),
            "created_at": job.get("created_at"),
            "updated_at": job.get("updated_at"),
            # Part 9.3: token-based progress-bar fields. All optional/
            # additive so older job documents (pre-dating this field set)
            # still deserialize fine with these as None.
            "total_tokens": job.get("total_tokens"),
            "estimated_seconds": job.get("estimated_seconds"),
            "stage": job.get("stage"),
            "started_at": job.get("started_at"),
        }

    @staticmethod
    def _calculate_average_similarity(results: dict) -> float:
        """Calculate average similarity from detection results."""
        if not results:
            return 0.0

        total = 0.0
        count = 0
        for doc_id, (_, doc_group, score) in results.items():
            total += score
            count += 1

        return total / count if count > 0 else 0.0

    @staticmethod
    def _calculate_max_similarity(results: dict) -> float:
        """Calculate max similarity from detection results."""
        if not results:
            return 0.0

        max_score = 0.0
        for doc_id, (_, doc_group, score) in results.items():
            max_score = max(max_score, score)

        return max_score
