"""Per-segment token-fingerprint analysis, corpus-wide boilerplate
down-weighting, and exhaustive pairwise token similarity (Part 5B.6 / 5B.7
and Part 13).

Mirrors ``ast_compare``'s status model (completed / unsupported_language /
parse_failed / not_applicable) so the two branches combine cleanly in
``aggregate.py``. Everything here is an exact set/count operation over
SHA-256 digests produced by ``winnowing`` — no MinHash/LSH anywhere.
"""

from __future__ import annotations

import logging
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .languages import ParseOutcome, UnsupportedLanguageError, parse_source
from .tokenizer import Token, tokenize_source
from .winnowing import DEFAULT_K, DEFAULT_W, Fingerprint, KGram, generate_kgrams, winnow

logger = logging.getLogger(__name__)

STATUS_COMPLETED = "completed"
STATUS_UNSUPPORTED_LANGUAGE = "unsupported_language"
STATUS_PARSE_FAILED = "parse_failed"
STATUS_NOT_APPLICABLE = "not_applicable"

MAX_USABLE_ERROR_RATIO = 0.4

# Fingerprints common across the corpus are *down-weighted* continuously
# (IDF-style — identical approach to ast_compare's rarity weighting) rather
# than hard-excluded by default: a hard cutoff that is too aggressive would
# erase exactly the evidence of widescale copying from one shared source,
# which is a real plagiarism scenario, not just "shared starter code" (Part
# 13 explicitly warns against blindly discarding common code). A hard
# exclusion is still applied, but only to fingerprints that are near
# -universal (present in almost every submission) in a corpus large enough
# for that to be meaningful — e.g. an identical license header or import
# block repeated verbatim by course-provided starter code. Both knobs are
# configurable, per Part 18 rule 7 ("do not hardcode similarity thresholds
# or weights throughout the code").
DEFAULT_BOILERPLATE_DOCUMENT_FREQUENCY_RATIO = 0.95
DEFAULT_BOILERPLATE_MIN_CORPUS_SIZE = 10


@dataclass
class TokenAnalysis:
    status: str
    language: str | None
    char_span: int
    tokens: list[Token] = field(default_factory=list)
    kgrams: list[KGram] = field(default_factory=list)
    fingerprints: list[Fingerprint] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def analyze_code_segment_tokens(
    source: str,
    language: str | None,
    k: int = DEFAULT_K,
    w: int = DEFAULT_W,
) -> TokenAnalysis:
    if not source.strip():
        return TokenAnalysis(
            status=STATUS_NOT_APPLICABLE, language=language, char_span=0,
            warnings=["empty code segment"],
        )
    if not language:
        return TokenAnalysis(
            status=STATUS_UNSUPPORTED_LANGUAGE, language=None, char_span=len(source),
            warnings=["language could not be determined"],
        )

    try:
        outcome: ParseOutcome = parse_source(source, language)
    except UnsupportedLanguageError as exc:
        return TokenAnalysis(
            status=STATUS_UNSUPPORTED_LANGUAGE, language=language, char_span=len(source),
            warnings=[str(exc)],
        )

    warnings: list[str] = []
    if outcome.error_ratio > MAX_USABLE_ERROR_RATIO:
        return TokenAnalysis(
            status=STATUS_PARSE_FAILED, language=language, char_span=len(source),
            warnings=[f"syntax error ratio too high ({outcome.error_ratio:.3f})"],
        )
    if outcome.has_syntax_errors:
        warnings.append(f"source has syntax errors (error_ratio={outcome.error_ratio:.3f})")

    tokens = tokenize_source(outcome)
    kgrams = generate_kgrams(tokens, k=k)
    fingerprints = winnow(kgrams, w=w)

    return TokenAnalysis(
        status=STATUS_COMPLETED,
        language=language,
        char_span=len(source),
        tokens=tokens,
        kgrams=kgrams,
        fingerprints=fingerprints,
        warnings=warnings,
    )


def compute_corpus_fingerprint_document_frequency(
    analyses: list[TokenAnalysis],
) -> tuple[Counter, int]:
    df: Counter = Counter()
    corpus_size = 0
    for analysis in analyses:
        if analysis.status != STATUS_COMPLETED:
            continue
        corpus_size += 1
        seen = {fp.hash_digest for fp in analysis.fingerprints}
        for digest in seen:
            df[digest] += 1
    return df, max(corpus_size, 1)


def _boilerplate_digests(
    df: Counter, corpus_size: int, threshold: float, min_corpus_size: int
) -> set[str]:
    if corpus_size < min_corpus_size:
        # Too small a corpus to meaningfully call anything "common to most
        # submissions" — exclude nothing (Part 13: "do not automatically
        # exclude all common code").
        return set()
    return {d for d, count in df.items() if (count / corpus_size) >= threshold}


def _digest_weight(digest: str, df: Counter, corpus_size: int) -> float:
    frequency = df.get(digest, 1)
    return max(0.0, math.log((corpus_size + 1) / (frequency + 1)) + 1e-9)


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    spans = sorted(spans)
    merged = [list(spans[0])]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]


@dataclass
class TokenComparisonResult:
    status: str
    whole_file_similarity: float = 0.0
    coverage_a: float = 0.0
    coverage_b: float = 0.0
    shared_fingerprint_count: int = 0
    excluded_boilerplate_count: int = 0
    matching_regions_a: list[tuple[int, int]] = field(default_factory=list)
    matching_regions_b: list[tuple[int, int]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def compare_tokens(
    analysis_a: TokenAnalysis,
    analysis_b: TokenAnalysis,
    corpus_df: Counter,
    corpus_size: int,
    boilerplate_threshold: float = DEFAULT_BOILERPLATE_DOCUMENT_FREQUENCY_RATIO,
    boilerplate_min_corpus_size: int = DEFAULT_BOILERPLATE_MIN_CORPUS_SIZE,
) -> TokenComparisonResult:
    if analysis_a.status != STATUS_COMPLETED or analysis_b.status != STATUS_COMPLETED:
        status = STATUS_NOT_APPLICABLE
        if STATUS_PARSE_FAILED in (analysis_a.status, analysis_b.status):
            status = STATUS_PARSE_FAILED
        elif STATUS_UNSUPPORTED_LANGUAGE in (analysis_a.status, analysis_b.status):
            status = STATUS_UNSUPPORTED_LANGUAGE
        return TokenComparisonResult(status=status, warnings=["token comparison skipped: " + status])

    group_a: dict[str, list[Fingerprint]] = defaultdict(list)
    for fp in analysis_a.fingerprints:
        group_a[fp.hash_digest].append(fp)
    group_b: dict[str, list[Fingerprint]] = defaultdict(list)
    for fp in analysis_b.fingerprints:
        group_b[fp.hash_digest].append(fp)

    boilerplate = _boilerplate_digests(
        corpus_df, corpus_size, boilerplate_threshold, boilerplate_min_corpus_size
    )

    filtered_a = {d for d in group_a if d not in boilerplate}
    filtered_b = {d for d in group_b if d not in boilerplate}

    shared_all = set(group_a) & set(group_b)
    shared = shared_all - boilerplate
    excluded_count = len(shared_all) - len(shared)

    # IDF-weighted containment similarity: common-to-many fingerprints
    # continuously approach zero weight instead of being hard-excluded
    # (see module docstring note above DEFAULT_BOILERPLATE_* for why a hard
    # cutoff alone is unsafe), while still-shared, distinctive fingerprints
    # drive the score.
    numerator = sum(_digest_weight(d, corpus_df, corpus_size) for d in shared)
    denom_a = sum(_digest_weight(d, corpus_df, corpus_size) for d in filtered_a)
    denom_b = sum(_digest_weight(d, corpus_df, corpus_size) for d in filtered_b)
    denom = denom_a + denom_b - numerator
    whole_file_similarity = max(0.0, min(1.0, (numerator / denom) if denom > 0 else 0.0))

    def regions(group: dict[str, list[Fingerprint]], digests: set[str]) -> list[tuple[int, int]]:
        spans = [
            (fp.start_byte, fp.end_byte)
            for d in digests
            for fp in group[d]
        ]
        return _merge_spans(spans)

    regions_a = regions(group_a, shared)
    regions_b = regions(group_b, shared)

    matched_chars_a = sum(e - s for s, e in regions_a)
    matched_chars_b = sum(e - s for s, e in regions_b)
    coverage_a = min(1.0, matched_chars_a / analysis_a.char_span) if analysis_a.char_span else 0.0
    coverage_b = min(1.0, matched_chars_b / analysis_b.char_span) if analysis_b.char_span else 0.0

    return TokenComparisonResult(
        status=STATUS_COMPLETED,
        whole_file_similarity=whole_file_similarity,
        coverage_a=coverage_a,
        coverage_b=coverage_b,
        shared_fingerprint_count=len(shared),
        excluded_boilerplate_count=excluded_count,
        matching_regions_a=regions_a,
        matching_regions_b=regions_b,
    )


__all__ = [
    "TokenAnalysis",
    "TokenComparisonResult",
    "analyze_code_segment_tokens",
    "compute_corpus_fingerprint_document_frequency",
    "compare_tokens",
    "STATUS_COMPLETED",
    "STATUS_UNSUPPORTED_LANGUAGE",
    "STATUS_PARSE_FAILED",
    "STATUS_NOT_APPLICABLE",
    "DEFAULT_BOILERPLATE_DOCUMENT_FREQUENCY_RATIO",
]
