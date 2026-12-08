"""Unified single-file text + code plagiarism orchestration (Part 7 / Part 8).

This module NEVER re-implements or mutates the existing text pipeline's
scoring. It is handed the existing text pipeline's own results dict
(exactly as ``PlagiarismDetector.detect()`` produces it today) and only:

1. Runs the new code pipeline (AST + token fingerprinting) across every
   submission's code segments, exhaustively (no MinHash/LSH).
2. Combines each submission pair's existing text score with its new code
   score into one unified score, using eligible-content-proportion weights
   per Part 7.1.
3. Returns results in the exact same shape the rest of the application
   already expects (``report_repository``/``report_service``/
   ``cluster_service`` all unpack ``[doc_id, doc_group, score]`` and
   ``doc_group[target] == [passages_list, similarity_score]`` — this module
   never changes that shape), plus a purely additive ``code_evidence``
   structure for anyone who wants the AST/token breakdown.

Guarantees (Part 7.1 Case A / Part 18):
- A submission with no code anywhere gets `code_weight == 0`, so its
  unified score is *exactly* its original text-only score — bit-for-bit,
  since the computation reduces to ``1.0 * text_score``.
- A failed/unsupported code comparison is never folded in as 0 similarity;
  the pair simply falls back to the text-only score with the failure
  recorded in ``code_evidence`` (never silently "no plagiarism").
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from itertools import combinations

from ..code.aggregate import combine_code_evidence
from ..code.ast_compare import (
    STATUS_COMPLETED as AST_STATUS_COMPLETED,
)
from ..code.ast_compare import (
    CodeASTAnalysis,
    analyze_code_segment,
    compare_ast,
    compute_corpus_document_frequency,
)
from ..code.token_compare import (
    STATUS_COMPLETED as TOKEN_STATUS_COMPLETED,
)
from ..code.token_compare import (
    TokenAnalysis,
    analyze_code_segment_tokens,
    compare_tokens,
    compute_corpus_fingerprint_document_frequency,
)
from ..common.models import Segment, SegmentedDocument

logger = logging.getLogger(__name__)

STATUS_NOT_APPLICABLE = "not_applicable"
STATUS_FAILED = "failed"
STATUS_LANGUAGE_MISMATCH = "language_mismatch_or_unsupported"


@dataclass
class SegmentPairEvidence:
    segment_a_id: str
    segment_b_id: str
    status: str
    code_score: float | None
    ast_whole_program_similarity: float | None = None
    token_whole_file_similarity: float | None = None
    matching_regions_a: list[tuple[int, int]] = field(default_factory=list)
    matching_regions_b: list[tuple[int, int]] = field(default_factory=list)
    # (first_page, last_page) of each segment in its source PDF; None for
    # files without pages (source files, notebooks, txt, ...).
    segment_a_pages: tuple[int, int] | None = None
    segment_b_pages: tuple[int, int] | None = None


@dataclass
class CodePairResult:
    status: str
    code_score: float | None
    segment_pairs: list[SegmentPairEvidence] = field(default_factory=list)


def _doc_content_lengths(segmented: SegmentedDocument) -> tuple[int, int]:
    """(eligible text chars, eligible code chars) for one submission."""
    text_len = sum(len(s.content) for s in segmented.text_segments() if s.content.strip())
    code_len = sum(len(s.content) for s in segmented.code_segments() if s.content.strip())
    return text_len, code_len


def _text_code_weights(segmented: SegmentedDocument) -> tuple[float, float]:
    """Part 7.1 Case C: eligible-content-proportion weights for one doc."""
    text_len, code_len = _doc_content_lengths(segmented)
    total = text_len + code_len
    if total <= 0:
        return 1.0, 0.0
    return text_len / total, code_len / total


class CodePipelineRunner:
    """Owns the per-segment AST/token analyses and corpus-wide document
    frequencies for one detection run, so every pair is compared against
    the same batch-level rarity/boilerplate statistics (Part 5A.4 /
    Part 13)."""

    def __init__(self, ast_weight: float = 0.5, token_weight: float = 0.5) -> None:
        self.ast_weight = ast_weight
        self.token_weight = token_weight
        self._ast_analyses: dict[str, CodeASTAnalysis] = {}
        self._token_analyses: dict[str, TokenAnalysis] = {}
        self._ast_df = None
        self._ast_corpus_size = 1
        self._token_df = None
        self._token_corpus_size = 1

    def prepare(self, segmented_docs: dict[str, SegmentedDocument]) -> None:
        start = time.perf_counter()
        logger.info(
            "Code pipeline prepare | documents=%d ast_weight=%.2f token_weight=%.2f",
            len(segmented_docs), self.ast_weight, self.token_weight,
        )
        languages: dict[str, int] = {}
        for doc_id, segmented in segmented_docs.items():
            for seg in segmented.code_segments():
                if not seg.content.strip():
                    continue
                languages[str(seg.language)] = languages.get(str(seg.language), 0) + 1
                seg_start = time.perf_counter()
                self._ast_analyses[seg.segment_id] = analyze_code_segment(seg.content, seg.language)
                self._token_analyses[seg.segment_id] = analyze_code_segment_tokens(
                    seg.content, seg.language
                )
                ast_status = getattr(self._ast_analyses[seg.segment_id], "status", "?")
                tok_status = getattr(self._token_analyses[seg.segment_id], "status", "?")
                level = logging.DEBUG
                if ast_status != AST_STATUS_COMPLETED or tok_status != TOKEN_STATUS_COMPLETED:
                    level = logging.WARNING
                logger.log(
                    level,
                    "Analysed code segment | doc=%s segment=%s lang=%s chars=%d ast=%s token=%s in %.1f ms",
                    doc_id, seg.segment_id, seg.language, len(seg.content),
                    ast_status, tok_status, (time.perf_counter() - seg_start) * 1000,
                )

        self._ast_df, self._ast_corpus_size = compute_corpus_document_frequency(
            list(self._ast_analyses.values())
        )
        self._token_df, self._token_corpus_size = compute_corpus_fingerprint_document_frequency(
            list(self._token_analyses.values())
        )
        logger.info(
            "Code pipeline prepared | segments=%d languages=%s ast_corpus=%s token_corpus=%s in %.0f ms",
            len(self._ast_analyses), languages, self._ast_corpus_size,
            self._token_corpus_size, (time.perf_counter() - start) * 1000,
        )

    def compare_segment_pair(self, seg_a: Segment, seg_b: Segment) -> SegmentPairEvidence:
        if (
            seg_a.language is None
            or seg_b.language is None
            or seg_a.language != seg_b.language
        ):
            logger.debug(
                "Segment pair skipped (language mismatch) | a=%s(%s) b=%s(%s)",
                seg_a.segment_id, seg_a.language, seg_b.segment_id, seg_b.language,
            )
            return SegmentPairEvidence(
                segment_a_id=seg_a.segment_id,
                segment_b_id=seg_b.segment_id,
                status=STATUS_LANGUAGE_MISMATCH,
                code_score=None,
            )

        ast_a = self._ast_analyses.get(seg_a.segment_id)
        ast_b = self._ast_analyses.get(seg_b.segment_id)
        token_a = self._token_analyses.get(seg_a.segment_id)
        token_b = self._token_analyses.get(seg_b.segment_id)
        if ast_a is None or ast_b is None or token_a is None or token_b is None:
            logger.warning(
                "Segment pair skipped (missing analysis) | a=%s b=%s",
                seg_a.segment_id, seg_b.segment_id,
            )
            return SegmentPairEvidence(
                segment_a_id=seg_a.segment_id, segment_b_id=seg_b.segment_id,
                status=STATUS_NOT_APPLICABLE, code_score=None,
            )

        ast_result = compare_ast(ast_a, ast_b, self._ast_df, self._ast_corpus_size)
        token_result = compare_tokens(token_a, token_b, self._token_df, self._token_corpus_size)
        combined = combine_code_evidence(
            ast_result, token_result, ast_weight=self.ast_weight, token_weight=self.token_weight
        )
        logger.debug(
            "Segment pair compared | a=%s b=%s ast_status=%s token_status=%s combined_status=%s code_score=%s",
            seg_a.segment_id, seg_b.segment_id, ast_result.status, token_result.status,
            combined.status, combined.code_score,
        )

        return SegmentPairEvidence(
            segment_a_id=seg_a.segment_id,
            segment_b_id=seg_b.segment_id,
            status=combined.status,
            code_score=combined.code_score,
            ast_whole_program_similarity=(
                ast_result.whole_program_similarity if ast_result.status == AST_STATUS_COMPLETED else None
            ),
            token_whole_file_similarity=(
                token_result.whole_file_similarity if token_result.status == TOKEN_STATUS_COMPLETED else None
            ),
            matching_regions_a=ast_result.matching_regions_a if ast_result.status == AST_STATUS_COMPLETED else [],
            matching_regions_b=ast_result.matching_regions_b if ast_result.status == AST_STATUS_COMPLETED else [],
        )

    def compare_documents(
        self, doc_a: SegmentedDocument, doc_b: SegmentedDocument
    ) -> CodePairResult:
        """Compare every code segment of doc_a against every code segment
        of doc_b; the submission-pair code score is the most suspicious
        (maximum) segment-pair score, per Part 8 ("never average segment
        similarity scores blindly... a simple average can hide copied
        content").
        """
        segs_a = [s for s in doc_a.code_segments() if s.content.strip()]
        segs_b = [s for s in doc_b.code_segments() if s.content.strip()]

        if not segs_a or not segs_b:
            logger.debug(
                "Document pair has no code on one side | a=%s(code_segs=%d) b=%s(code_segs=%d)",
                doc_a.document_id, len(segs_a), doc_b.document_id, len(segs_b),
            )
            return CodePairResult(status=STATUS_NOT_APPLICABLE, code_score=None)

        pair_evidence: list[SegmentPairEvidence] = []
        best_score: float | None = None
        for seg_a in segs_a:
            for seg_b in segs_b:
                evidence = self.compare_segment_pair(seg_a, seg_b)
                evidence.segment_a_pages = seg_a.page_span
                evidence.segment_b_pages = seg_b.page_span
                pair_evidence.append(evidence)
                if evidence.code_score is not None and (
                    best_score is None or evidence.code_score > best_score
                ):
                    best_score = evidence.code_score

        if best_score is not None:
            status = "completed"
        else:
            statuses = {e.status for e in pair_evidence}
            status = STATUS_FAILED if statuses - {STATUS_NOT_APPLICABLE, STATUS_LANGUAGE_MISMATCH} else STATUS_NOT_APPLICABLE
            if status == STATUS_FAILED:
                logger.warning(
                    "Code comparison FAILED for document pair | a=%s b=%s statuses=%s",
                    doc_a.document_id, doc_b.document_id, sorted(statuses),
                )

        logger.debug(
            "Document pair code result | a=%s b=%s segment_pairs=%d status=%s best_score=%s",
            doc_a.document_id, doc_b.document_id, len(pair_evidence), status, best_score,
        )
        return CodePairResult(status=status, code_score=best_score, segment_pairs=pair_evidence)


def _segment_pair_dict(sp: SegmentPairEvidence) -> dict:
    entry = {
        "segment_a": sp.segment_a_id,
        "segment_b": sp.segment_b_id,
        "status": sp.status,
        "code_score": sp.code_score,
        "ast_whole_program_similarity": sp.ast_whole_program_similarity,
        "token_whole_file_similarity": sp.token_whole_file_similarity,
    }
    # Additive and PDF-only: lets a report point at the pages a matched
    # code block came from. Absent for every other file kind, so existing
    # evidence entries are unchanged.
    if sp.segment_a_pages is not None:
        entry["segment_a_pages"] = list(sp.segment_a_pages)
    if sp.segment_b_pages is not None:
        entry["segment_b_pages"] = list(sp.segment_b_pages)
    return entry


def unify_results(
    text_results: dict[str, list],
    segmented_docs: dict[str, SegmentedDocument],
    *,
    ast_weight: float = 0.5,
    token_weight: float = 0.5,
) -> tuple[dict[str, list], dict]:
    """Combine the existing text-pipeline results with the new code
    pipeline into one unified results dict of the *same shape* the rest of
    the app already expects, plus a separate, additive code-evidence dict.

    ``ast_weight``/``token_weight`` are the professor-configurable
    ASTScore/TokenScore weights (Part 6.2 of the ZIP-submission spec);
    they default to the pre-existing 0.5/0.5 split so omitting them is a
    no-op for every caller that predates configurable weights.
    """
    _start = time.perf_counter()
    logger.info(
        "Unifying text+code results | documents=%d segmented=%d ast_weight=%.2f token_weight=%.2f",
        len(text_results), len(segmented_docs), ast_weight, token_weight,
    )
    runner = CodePipelineRunner(ast_weight=ast_weight, token_weight=token_weight)
    runner.prepare(segmented_docs)

    doc_ids = list(text_results.keys())
    weights = {
        doc_id: _text_code_weights(segmented_docs[doc_id])
        for doc_id in doc_ids
        if doc_id in segmented_docs
    }

    pairwise_code: dict[tuple[str, str], CodePairResult] = {}
    for doc_a, doc_b in combinations(doc_ids, 2):
        seg_a = segmented_docs.get(doc_a)
        seg_b = segmented_docs.get(doc_b)
        if seg_a is None or seg_b is None:
            continue
        pairwise_code[(doc_a, doc_b)] = runner.compare_documents(seg_a, seg_b)
    _scored = sum(1 for r in pairwise_code.values() if r.code_score is not None)
    logger.info(
        "Pairwise code comparison done | pairs=%d with_code_score=%d in %.0f ms",
        len(pairwise_code), _scored, (time.perf_counter() - _start) * 1000,
    )

    def get_code_result(a: str, b: str) -> CodePairResult:
        return pairwise_code.get((a, b)) or pairwise_code.get((b, a)) or CodePairResult(
            status=STATUS_NOT_APPLICABLE, code_score=None
        )

    unified_results: dict[str, list] = {}
    code_evidence: dict[str, dict] = {}

    for doc_id, (doc_ref, doc_group, text_overall_score) in text_results.items():
        text_weight, code_weight = weights.get(doc_id, (1.0, 0.0))
        this_doc_segmented = segmented_docs.get(doc_id)
        new_doc_group: dict[str, list] = {}
        code_evidence_for_doc: dict[str, dict] = {}

        best_code_score_for_doc: float | None = None

        # The existing text pipeline's early-exit path (no shingles at all,
        # e.g. every submission is code-only with empty text content) and
        # its normal "no candidate pairs found via LSH" path both return an
        # *empty* doc_group for a document rather than a zero-valued entry
        # per other document. The latter is routine, expected text-pipeline
        # behavior (genuinely dissimilar documents) and must stay untouched
        # for the text-regression guarantee (Part 16.5) -- synthesizing an
        # entry there would inject a comparison the original pipeline never
        # reported. So we only add a synthetic target when there is actual
        # code on *both* sides of the pair to compare (the code-only-batch
        # case this guards against always has that); a text-only pair with
        # no doc_group entry is left exactly as the text pipeline produced
        # it, i.e. simply absent.
        own_has_code = bool([s for s in this_doc_segmented.code_segments() if s.content.strip()]) if this_doc_segmented else False
        code_bearing_targets = set()
        if own_has_code:
            for other_id in doc_ids:
                if other_id == doc_id:
                    continue
                other_segmented = segmented_docs.get(other_id)
                if other_segmented and any(
                    s.content.strip() for s in other_segmented.code_segments()
                ):
                    code_bearing_targets.add(other_id)

        target_ids = set(doc_group.keys()) | code_bearing_targets
        for target_doc_id in sorted(target_ids):
            passages_list, text_pair_score = doc_group.get(target_doc_id, ([], 0.0))
            code_result = get_code_result(doc_id, target_doc_id)

            if code_result.code_score is None:
                # No usable code evidence for this pair (none/unsupported/
                # failed) -> fall back to the text-only score rather than
                # silently treating missing code evidence as 0 similarity.
                unified_pair_score = text_pair_score
            else:
                other_weight = weights.get(target_doc_id, (1.0, 0.0))
                pair_text_weight = (text_weight + other_weight[0]) / 2.0
                pair_code_weight = 1.0 - pair_text_weight
                unified_pair_score = (
                    pair_text_weight * text_pair_score + pair_code_weight * code_result.code_score
                )
                if best_code_score_for_doc is None or code_result.code_score > best_code_score_for_doc:
                    best_code_score_for_doc = code_result.code_score

            unified_pair_score = max(0.0, min(1.0, unified_pair_score))
            new_doc_group[target_doc_id] = [passages_list, unified_pair_score]

            code_evidence_for_doc[target_doc_id] = {
                "status": code_result.status,
                "code_score": code_result.code_score,
                "segment_pairs": [_segment_pair_dict(sp) for sp in code_result.segment_pairs],
            }

        if code_weight > 0 and best_code_score_for_doc is not None:
            unified_overall_score = (
                text_weight * text_overall_score + code_weight * (best_code_score_for_doc * 100.0)
            )
        else:
            # No usable code evidence anywhere for this document -> preserve
            # the existing text-only overall score exactly (Part 7.1 Case A).
            unified_overall_score = text_overall_score

        unified_overall_score = max(0.0, min(100.0, unified_overall_score))
        logger.debug(
            "Unified doc score | doc=%s text_overall=%.2f text_w=%.2f code_w=%.2f best_code=%s -> %.2f",
            doc_id, text_overall_score, text_weight, code_weight,
            best_code_score_for_doc, unified_overall_score,
        )
        unified_results[doc_id] = [doc_ref, new_doc_group, round(unified_overall_score, 2)]
        code_evidence[doc_id] = code_evidence_for_doc

    logger.info(
        "Unify complete | documents=%d total_elapsed=%.0f ms",
        len(unified_results), (time.perf_counter() - _start) * 1000,
    )
    return unified_results, code_evidence


__all__ = [
    "CodePipelineRunner",
    "CodePairResult",
    "SegmentPairEvidence",
    "unify_results",
]
