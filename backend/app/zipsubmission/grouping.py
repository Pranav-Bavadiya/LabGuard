"""Cross-student file grouping by extension (Part 4) and ZIP-level,
file-size-weighted score aggregation (Part 8).

This module is intentionally pure/dataclass-oriented and knows nothing about
MongoDB, FastAPI, or how files were extracted -- it only groups and
aggregates, so it can be unit tested without any infrastructure and reused
identically by the orchestration layer.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass, field
from enum import Enum


class FileAnalysisStatus(str, Enum):
    ANALYZED = "analyzed"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    EMPTY = "empty"


@dataclass
class SubmissionFile:
    """One file belonging to one parent student submission, ready for
    cross-student grouping. ``submission_id`` is the single ZIP's (or, for a
    non-ZIP individual submission treated uniformly, the lone file's)
    parent-submission identity -- never a new identity of its own (Part 18
    rule 7)."""

    submission_id: str
    student_id: str
    relative_path: str
    extension: str
    size_bytes: int


@dataclass
class FileScore:
    """The analysis outcome for one file. ``score`` is ``None`` whenever the
    file could not be analyzed at all (unsupported type, parse failure, or
    genuinely empty content) -- this must never be silently treated as 0.0
    (Part 15 "never silently convert an analysis failure into a 0%
    plagiarism score"; Part 8 "do not count unsupported or failed files as
    zero-plagiarism files")."""

    submission_file: SubmissionFile
    score: float | None
    status: FileAnalysisStatus


def normalized_filename(relative_path: str) -> str:
    """Case-insensitive ``filename.extension`` key for a file, ignoring any
    folder path (``src/Task1.PY`` and ``task1.py`` both -> ``task1.py``).

    Both ``/`` and ``\\`` are treated as path separators so a Windows-style
    path can never leak a folder component into the match key.
    """
    return posixpath.basename((relative_path or "").replace("\\", "/")).lower()


def group_files_by_extension(
    files: list[SubmissionFile],
) -> dict[str, list[SubmissionFile]]:
    """Group files across different students' submissions by (lowercased)
    extension (Part 4). Retained as a coarse grouping helper; the detection
    pipeline itself now uses :func:`group_files_by_filename` so only files
    with the same filename AND extension are ever compared."""
    groups: dict[str, list[SubmissionFile]] = {}
    for f in files:
        groups.setdefault(f.extension.lower(), []).append(f)
    return groups


def group_files_by_filename(
    files: list[SubmissionFile],
) -> dict[str, list[SubmissionFile]]:
    """Group files by their case-insensitive ``filename.extension`` (folder
    path ignored). Two files can only ever be compared if they land in the
    same group, which enforces strict one-to-one matching: ``task1.py`` is
    only grouped with other ``task1.py`` files, never ``task2.py`` or
    ``solution.py``, and never ``task1.txt``."""
    groups: dict[str, list[SubmissionFile]] = {}
    for f in files:
        groups.setdefault(normalized_filename(f.relative_path), []).append(f)
    return groups


def eligible_cross_student_pairs(
    files: list[SubmissionFile],
) -> list[tuple[SubmissionFile, SubmissionFile]]:
    """Return every (file_a, file_b) pair where the two files belong to
    *different* student submissions AND share the same case-insensitive
    filename and extension (folder path ignored). Files from the same
    submission are never paired (Part 4 rule 2 / Part 18 rule 9), and files
    whose filename or extension differ are skipped.

    Pairs are deduplicated by unordered (submission_id, path) so the same
    two files are never compared twice regardless of input ordering.
    """
    pairs: list[tuple[SubmissionFile, SubmissionFile]] = []
    seen: set[tuple[str, str]] = set()
    n = len(files)
    for i in range(n):
        for j in range(i + 1, n):
            a, b = files[i], files[j]
            if a.submission_id == b.submission_id:
                continue  # same student/submission -- never a plagiarism pair
            if normalized_filename(a.relative_path) != normalized_filename(b.relative_path):
                continue  # different filename or extension -- skip
            key = tuple(sorted((f"{a.submission_id}:{a.relative_path}", f"{b.submission_id}:{b.relative_path}")))
            if key in seen:
                continue
            seen.add(key)
            pairs.append((a, b))
    return pairs


def weighted_zip_score(file_scores: list[FileScore]) -> tuple[float | None, str]:
    """Part 8's exact file-size-weighted-average formula for one parent
    submission:

        ZIPScore = sum(FileSize_i * FileScore_i) / sum(FileSize_i)

    Only files with status == ANALYZED and a non-None score contribute to
    both the numerator and the denominator -- unsupported/failed/empty
    files are excluded entirely rather than counted as zero (Part 8).

    Returns ``(score, status)`` where ``status`` is one of:
      - "ok": score is a valid float weighted average.
      - "partial": some files failed/were unsupported but at least one
        analyzable file remains, so the score reflects only those.
      - "insufficient": no file could be analyzed at all -- score is
        ``None``, never 0.0 (Part 8 "If no files are analyzable, return an
        appropriate failed or insufficient-content status rather than a
        zero score").
    """
    eligible = [
        fs for fs in file_scores
        if fs.status == FileAnalysisStatus.ANALYZED
        and fs.score is not None
        and fs.submission_file.size_bytes > 0
    ]

    any_failed_or_unsupported = any(
        fs.status != FileAnalysisStatus.ANALYZED for fs in file_scores
    )

    if not eligible:
        return None, "insufficient"

    total_size = sum(fs.submission_file.size_bytes for fs in eligible)
    if total_size <= 0:
        # Defensive: all eligible files reported zero size (shouldn't
        # happen given the filter above, but guard against division by
        # zero per Part 8 explicitly).
        return None, "insufficient"

    weighted_sum = sum(fs.submission_file.size_bytes * fs.score for fs in eligible)
    score = weighted_sum / total_size

    status = "partial" if any_failed_or_unsupported else "ok"
    return score, status


@dataclass
class ZipAggregationResult:
    submission_id: str
    score: float | None
    status: str
    file_scores: list[FileScore] = field(default_factory=list)

    @property
    def per_file_breakdown(self) -> list[dict]:
        """Compact, report-friendly per-file breakdown (Part 8 "Preserve
        file-level scores and evidence in the final report")."""
        return [
            {
                "relative_path": fs.submission_file.relative_path,
                "extension": fs.submission_file.extension,
                "size_bytes": fs.submission_file.size_bytes,
                "score": fs.score,
                "status": fs.status.value,
            }
            for fs in self.file_scores
        ]


def aggregate_submission_zip_score(
    submission_id: str, file_scores: list[FileScore]
) -> ZipAggregationResult:
    score, status = weighted_zip_score(file_scores)
    return ZipAggregationResult(
        submission_id=submission_id,
        score=score,
        status=status,
        file_scores=file_scores,
    )


def aggregate_pairwise_file_scores_to_submission_pair(
    file_pair_scores: list[tuple[int, int, float]],
) -> float | None:
    """Collapse several per-file pairwise scores between the SAME two
    parent submissions (e.g. main.cpp<->main.cpp AND helper.cpp<->helper.cpp
    both compared between student A and student B) into one pairwise
    submission-to-submission similarity score.

    Each element is ``(size_a_bytes, size_b_bytes, score)`` for one
    file-pair within this submission pair. Uses the same file-size-weighted
    average formula as a submission's own overall score
    (:func:`weighted_zip_score`), applied here across the file-pairs that
    make up one submission-to-submission comparison, weighting each
    file-pair by the combined size of the two files being compared:

        PairScore = sum((size_a_i + size_b_i) * score_i) / sum(size_a_i + size_b_i)

    This intentionally replaces an earlier version that took the max
    across file-pairs: a max let one small, heavily-copied file dominate
    the whole submission-pair score even when a submission's other files
    were unrelated, which made the pairwise number inconsistent with (and
    often much higher than) that same submission's own, size-weighted
    overall score. Weighting both by file size keeps them on the same
    basis -- a pair with one short, fully-copied file and three large,
    original files now scores low on both the pairwise comparison and the
    submission's own card, rather than only on the latter.

    A file-pair whose two files are both reported as zero bytes
    contributes no weight and is excluded, the same way
    ``weighted_zip_score`` excludes zero-size files, so it can't silently
    turn the result into a 0/0 average.
    """
    eligible = [
        (size_a, size_b, score)
        for size_a, size_b, score in file_pair_scores
        if (size_a + size_b) > 0
    ]
    if not eligible:
        return None

    total_weight = sum(size_a + size_b for size_a, size_b, _ in eligible)
    weighted_sum = sum((size_a + size_b) * score for size_a, size_b, score in eligible)
    return weighted_sum / total_weight


__all__ = [
    "FileAnalysisStatus",
    "SubmissionFile",
    "FileScore",
    "ZipAggregationResult",
    "normalized_filename",
    "group_files_by_extension",
    "group_files_by_filename",
    "eligible_cross_student_pairs",
    "weighted_zip_score",
    "aggregate_submission_zip_score",
    "aggregate_pairwise_file_scores_to_submission_pair",
]
