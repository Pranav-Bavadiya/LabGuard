"""Wires ZIP-submission extraction + cross-student grouping + the EXISTING
text/code pipelines + Part 8's file-size-weighted aggregation into one
results-shape-compatible pass, kept separate from the normal single-file
orchestration path in ``detection_orchestration_service.py`` (Part 3: "Do
not mix ZIP extraction logic into the existing text or code plagiarism
detection modules").

This module is a pure/async-free orchestration layer: it takes already-
fetched ZIP bytes for each ZIP submission and returns results in the exact
same ``{doc_id: [doc_id, doc_group, score]}`` shape the rest of the system
already expects (Part 10), plus a separate, additive per-submission ZIP
aggregation breakdown (Part 8 "preserve file-level scores and evidence").
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .zip_extractor import (
    ExtractedFile,
    ExtractionStatus,
    ZipValidationError,
    extract_zip_submission,
)
from .grouping import (
    FileAnalysisStatus,
    FileScore,
    SubmissionFile,
    aggregate_pairwise_file_scores_to_submission_pair,
    aggregate_submission_zip_score,
    eligible_cross_student_pairs,
    group_files_by_filename,
)
from ..storage.structured_extractor import extract_structured
from ..storage.docx_parser import (
    CorruptedFileError,
    DocumentParser,
    EmptyFileError,
    FileParseError,
    UnsupportedFileTypeError,
)
from ..plagiarism.common.segmentation import segment_document
from ..plagiarism.orchestration.pipeline import CodePipelineRunner, _text_code_weights
from ..services.detection_service import PlagiarismConfig, PlagiarismDetector
from ..services.document_service import Document

logger = logging.getLogger(__name__)


@dataclass
class ZipSubmissionInput:
    submission_id: str  # parent submission/document id -- never a new identity
    student_id: str
    zip_filename: str
    zip_content: bytes


def _file_key(submission_id: str, relative_path: str) -> str:
    return f"{submission_id}::{relative_path}"


def _empty_segmented(key: str, filename: str):
    from ..plagiarism.common.models import SegmentedDocument

    return SegmentedDocument(document_id=key, filename=filename, detected_file_type="other", segments=[])


def _load_extracted_file(
    submission_id: str, extracted: ExtractedFile
):
    """Mirror ``DetectionOrchestrationService._load_submission``'s per-file
    extraction/segmentation logic, but for one file already pulled out of a
    ZIP rather than a whole submission's single uploaded file.

    Returns ``(document_or_none, segmented_document, status)``.
    """
    key = _file_key(submission_id, extracted.relative_path)

    if not extracted.content:
        logger.debug("ZIP entry empty: %s", key)
        return None, _empty_segmented(key, extracted.filename), FileAnalysisStatus.EMPTY

    try:
        extraction = extract_structured(extracted.content, extracted.filename, key)
    except (CorruptedFileError, EmptyFileError, UnsupportedFileTypeError, FileParseError) as exc:
        logger.warning("ZIP entry %s failed extraction: %s", key, exc)
        return None, _empty_segmented(key, extracted.filename), FileAnalysisStatus.FAILED
    except Exception as exc:  # defensive: an unsupported/unknown file kind
        logger.warning("ZIP entry %s unsupported: %s", key, exc)
        return None, _empty_segmented(key, extracted.filename), FileAnalysisStatus.UNSUPPORTED

    segmented = segment_document(extraction, key)

    if segmented.has_code:
        joined_text = "\n\n".join(
            s.content for s in segmented.text_segments() if s.content.strip()
        )
        text_content = DocumentParser._normalize_text(joined_text) if joined_text else ""
    else:
        text_content = DocumentParser._normalize_text(extraction.full_text) if extraction.full_text else ""

    if not text_content and not segmented.has_code:
        logger.debug("ZIP entry has no analysable content: %s", key)
        return None, segmented, FileAnalysisStatus.EMPTY

    logger.debug(
        "ZIP entry loaded: %s | text_chars=%d has_code=%s",
        key, len(text_content or ""), segmented.has_code,
    )

    doc = Document(id=key, filename=extracted.filename, content=text_content or "")
    return doc, segmented, FileAnalysisStatus.ANALYZED


def run_zip_aware_detection(
    zip_submissions: list[ZipSubmissionInput],
    *,
    ast_weight: float = 0.5,
    token_weight: float = 0.5,
    text_config: PlagiarismConfig | None = None,
) -> tuple[dict[str, list], dict[str, dict]]:
    """Run the full ZIP-submission workflow (Parts 3-8) for a batch of ZIP
    submissions and return ``(results, zip_aggregation)`` where ``results``
    matches the existing ``{doc_id: [doc_id, doc_group, score]}`` shape
    (one entry per parent submission, Part 18 rule 7) and
    ``zip_aggregation`` carries the per-submission file-level breakdown
    (Part 8/Part 10) keyed by submission id.
    """
    _run_start = time.perf_counter()
    logger.info(
        "ZIP-aware detection started | zip_submissions=%d ast_weight=%.2f token_weight=%.2f",
        len(zip_submissions), ast_weight, token_weight,
    )
    text_config = text_config or PlagiarismConfig()
    detector = PlagiarismDetector(text_config)

    submission_files: list[SubmissionFile] = []
    file_docs: dict[str, Document] = {}
    file_segmented: dict[str, object] = {}
    file_status: dict[str, FileAnalysisStatus] = {}
    submission_warnings: dict[str, list[str]] = {s.submission_id: [] for s in zip_submissions}

    for zs in zip_submissions:
        logger.debug(
            "Processing ZIP submission | submission_id=%s student_id=%s file=%r size_bytes=%d",
            zs.submission_id, zs.student_id, zs.zip_filename, len(zs.zip_content),
        )
        try:
            extraction_result = extract_zip_submission(zs.zip_content, zs.zip_filename)
        except ZipValidationError as exc:
            logger.warning("ZIP submission %s rejected: %s", zs.submission_id, exc)
            submission_warnings[zs.submission_id].append(str(exc))
            continue

        for note, status in extraction_result.skipped:
            submission_warnings[zs.submission_id].append(f"{note}: {status.value}")

        for extracted in extraction_result.files:
            key = _file_key(zs.submission_id, extracted.relative_path)
            sub_file = SubmissionFile(
                submission_id=zs.submission_id,
                student_id=zs.student_id,
                relative_path=extracted.relative_path,
                extension=extracted.extension,
                size_bytes=extracted.size_bytes,
            )
            submission_files.append(sub_file)

            doc, segmented, status = _load_extracted_file(zs.submission_id, extracted)
            file_status[key] = status
            if doc is not None:
                file_docs[key] = doc
            if segmented is not None:
                file_segmented[key] = segmented

    _status_counts: dict[str, int] = {}
    for _st in file_status.values():
        _status_counts[_st.value] = _status_counts.get(_st.value, 0) + 1
    logger.info(
        "ZIP extraction complete | files=%d status_counts=%s elapsed=%.0f ms",
        len(submission_files), _status_counts, (time.perf_counter() - _run_start) * 1000,
    )

    if not submission_files:
        logger.warning("ZIP-aware detection: no usable files in any ZIP submission")
        return {}, {
            zs.submission_id: {"status": "insufficient", "score": None, "files": [],
                                 "warnings": submission_warnings[zs.submission_id]}
            for zs in zip_submissions
        }

    # --- Run the existing code pipeline ONCE across every extracted code
    # segment from every ZIP submission, so corpus-wide rarity/boilerplate
    # statistics (Part 14 "cache intermediate results", Part 13 existing
    # convention) are computed over the whole batch, not per extension
    # group or per pair. ---
    code_runner = CodePipelineRunner(ast_weight=ast_weight, token_weight=token_weight)
    _t = time.perf_counter()
    code_runner.prepare({k: v for k, v in file_segmented.items()})
    logger.debug("Code pipeline prepared for %d segmented file(s) in %.0f ms", len(file_segmented), (time.perf_counter() - _t) * 1000)

    # --- Group by case-insensitive filename + extension (folder path
    # ignored) and compare every eligible cross-student file pair within
    # each group. Strict one-to-one matching: ``task1.py`` is only ever
    # compared with other students' ``task1.py``. Files whose filename or
    # extension differ never share a group, so neither the text nor the
    # code comparison is run for them. ---
    groups = group_files_by_filename(submission_files)
    file_pair_scores: dict[tuple[str, str], float] = {}

    for group_name, files_in_group in groups.items():
        pairs = eligible_cross_student_pairs(files_in_group)
        logger.debug(
            "Filename group %r | files=%d eligible_cross_student_pairs=%d",
            group_name, len(files_in_group), len(pairs),
        )
        if not pairs:
            continue

        # Text side: run the EXISTING text pipeline ONCE across every
        # text-bearing file in this filename group (Part 5 "do not
        # rewrite the existing text pipeline"), then read off just the
        # pairwise scores for the eligible cross-student pairs.
        group_keys = {_file_key(f.submission_id, f.relative_path) for f in files_in_group}
        group_text_docs = [file_docs[k] for k in group_keys if k in file_docs]
        text_pair_scores: dict[tuple[str, str], float] = {}
        if len(group_text_docs) >= 2:
            try:
                _t = time.perf_counter()
                group_text_results = detector.detect(group_text_docs)
                logger.debug(
                    "Text pipeline for filename group %r | docs=%d in %.0f ms",
                    group_name, len(group_text_docs), (time.perf_counter() - _t) * 1000,
                )
            except Exception:
                logger.exception("Text pipeline failed for filename group %r", group_name)
                group_text_results = {}
            for doc_id, (_, doc_group, _score) in group_text_results.items():
                for target_id, (_, pair_score) in doc_group.items():
                    text_pair_scores[(doc_id, target_id)] = pair_score

        for file_a, file_b in pairs:
            key_a = _file_key(file_a.submission_id, file_a.relative_path)
            key_b = _file_key(file_b.submission_id, file_b.relative_path)

            text_score = text_pair_scores.get((key_a, key_b)) or text_pair_scores.get((key_b, key_a)) or 0.0

            seg_a = file_segmented.get(key_a)
            seg_b = file_segmented.get(key_b)
            code_score = None
            if seg_a is not None and seg_b is not None:
                code_result = code_runner.compare_documents(seg_a, seg_b)
                code_score = code_result.code_score

            text_w, code_w = _text_code_weights(seg_a) if seg_a is not None else (1.0, 0.0)
            if code_score is None:
                combined = text_score
            else:
                combined = text_w * text_score + code_w * code_score

            file_pair_scores[(key_a, key_b)] = combined
            logger.debug(
                "File pair scored | a=%s b=%s text=%.3f code=%s weights=(%.2f,%.2f) combined=%.3f",
                key_a, key_b, text_score,
                f"{code_score:.3f}" if code_score is not None else "n/a",
                text_w, code_w, combined,
            )

    # --- Per-file overall score: the strongest match this file had
    # against any other student's file of the same kind (mirrors the
    # existing single-document convention of one aggregate score per
    # document rather than per pair). ---
    per_file_best: dict[str, float] = {}
    for (key_a, key_b), score in file_pair_scores.items():
        if score > per_file_best.get(key_a, -1.0):
            per_file_best[key_a] = score
        if score > per_file_best.get(key_b, -1.0):
            per_file_best[key_b] = score

    # --- Part 8: file-size-weighted ZIP-level score per submission. ---
    results: dict[str, list] = {}
    zip_aggregation: dict[str, dict] = {}

    submissions_by_id = {zs.submission_id: zs for zs in zip_submissions}
    files_by_submission: dict[str, list[SubmissionFile]] = {}
    file_size_by_key: dict[str, int] = {}
    for f in submission_files:
        files_by_submission.setdefault(f.submission_id, []).append(f)
        file_size_by_key[_file_key(f.submission_id, f.relative_path)] = f.size_bytes

    for submission_id, files in files_by_submission.items():
        file_scores: list[FileScore] = []
        for f in files:
            key = _file_key(submission_id, f.relative_path)
            status = file_status.get(key, FileAnalysisStatus.FAILED)
            score = per_file_best.get(key)
            if status == FileAnalysisStatus.ANALYZED and score is None:
                # Analyzed but never matched against anything (no other
                # student had a comparable file) -- treat as a clean 0.0,
                # NOT as a failure; it genuinely was analyzed.
                score = 0.0
            file_scores.append(FileScore(submission_file=f, score=score, status=status))

        agg = aggregate_submission_zip_score(submission_id, file_scores)
        logger.debug(
            "ZIP aggregate | submission_id=%s files=%d status=%s score=%s",
            submission_id, len(file_scores), agg.status, agg.score,
        )

        # Per-submission-pair scores for the similarity matrix / clustering
        # (Part 13): collapse this submission's file-pair scores against
        # each OTHER submission into one pairwise value via a file-size-
        # weighted average (the same Part 8 formula used for a
        # submission's own overall score), so the pairwise number and the
        # submission's own card are computed on the same basis.
        doc_group: dict[str, list] = {}
        other_submission_pairs: dict[str, list[tuple[int, int, float]]] = {}
        for (key_a, key_b), score in file_pair_scores.items():
            sub_a = key_a.split("::", 1)[0]
            sub_b = key_b.split("::", 1)[0]
            size_a = file_size_by_key.get(key_a, 0)
            size_b = file_size_by_key.get(key_b, 0)
            if sub_a == submission_id:
                other_submission_pairs.setdefault(sub_b, []).append((size_a, size_b, score))
            elif sub_b == submission_id:
                other_submission_pairs.setdefault(sub_a, []).append((size_a, size_b, score))

        for other_id, triples in other_submission_pairs.items():
            pair_score = aggregate_pairwise_file_scores_to_submission_pair(triples)
            if pair_score is not None:
                doc_group[other_id] = [[], pair_score]

        # The rest of the app's overall per-document score (this list's
        # third element) is consistently on a 0-100 scale -- see
        # ``detection_service._compute_doc_similarity``'s "Convert to
        # percentage (0-100 scale)" and ``unify_results``'s clamp to
        # [0.0, 100.0] -- while ``agg.score`` here is the Part 8 weighted
        # average of 0-1 fractional per-file scores. Scale it up so a
        # ZIP submission's overall score is directly comparable to a
        # normal submission's (average/max similarity calculations and
        # the Part 7 threshold filter both rely on this being one
        # consistent scale across the merged results dict).
        overall_score_0_100 = round((agg.score if agg.score is not None else 0.0) * 100.0, 2)
        results[submission_id] = [submission_id, doc_group, overall_score_0_100]

        zip_aggregation[submission_id] = {
            "status": agg.status,
            # Reported on the same 0-100 scale as the merged results entry
            # above and as average_similarity/max_similarity elsewhere in
            # the report, so a professor reading the report never has to
            # mentally rescale one field vs. another.
            "score": overall_score_0_100 if agg.score is not None else None,
            "files": agg.per_file_breakdown,
            "warnings": submission_warnings.get(submission_id, []),
        }

    logger.info(
        "ZIP-aware detection finished | submissions=%d file_pairs=%d total_elapsed=%.0f ms",
        len(results), len(file_pair_scores), (time.perf_counter() - _run_start) * 1000,
    )
    return results, zip_aggregation


__all__ = ["ZipSubmissionInput", "run_zip_aware_detection"]
