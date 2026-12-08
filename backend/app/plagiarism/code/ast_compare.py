"""AST-based code comparison: per-segment analysis, corpus-wide rarity
weighting, and exhaustive pairwise comparison.

For the ~100-submission scale this system targets, Part 5A.4 explicitly
calls for exhaustive pairwise comparison instead of MinHash/LSH candidate
filtering, so that is what this module does: every subtree fingerprint
comparison below is an exact set/multiset operation over SHA-256 digests,
never a probabilistic sketch.
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from dataclasses import dataclass, field

from .ast_features import ASTFeatures, SubtreeFingerprint, extract_features
from .ast_normalize import ASTNormalizer
from .languages import ParseOutcome, UnsupportedLanguageError, parse_source

logger = logging.getLogger(__name__)

STATUS_COMPLETED = "completed"
STATUS_UNSUPPORTED_LANGUAGE = "unsupported_language"
STATUS_PARSE_FAILED = "parse_failed"
STATUS_NOT_APPLICABLE = "not_applicable"

# Above this syntax-error ratio we refuse to trust the AST (Part 15: parser
# failures must not silently mean "no plagiarism" — they get an explicit
# status instead of a zero score).
MAX_USABLE_ERROR_RATIO = 0.4


@dataclass
class CodeASTAnalysis:
    """Per-segment AST analysis result. ``status`` tells the caller whether
    ``features`` can be trusted at all."""

    status: str
    language: str | None
    char_span: int
    features: ASTFeatures | None = None
    error_ratio: float | None = None
    warnings: list[str] = field(default_factory=list)


def analyze_code_segment(source: str, language: str | None) -> CodeASTAnalysis:
    if not source.strip():
        return CodeASTAnalysis(
            status=STATUS_NOT_APPLICABLE, language=language, char_span=0,
            warnings=["empty code segment"],
        )

    if not language:
        return CodeASTAnalysis(
            status=STATUS_UNSUPPORTED_LANGUAGE, language=None, char_span=len(source),
            warnings=["language could not be determined"],
        )

    try:
        outcome: ParseOutcome = parse_source(source, language)
    except UnsupportedLanguageError as exc:
        return CodeASTAnalysis(
            status=STATUS_UNSUPPORTED_LANGUAGE, language=language, char_span=len(source),
            warnings=[str(exc)],
        )

    warnings: list[str] = []
    if outcome.has_syntax_errors:
        warnings.append(
            f"source has syntax errors (error_ratio={outcome.error_ratio:.3f})"
        )

    if outcome.error_ratio > MAX_USABLE_ERROR_RATIO:
        return CodeASTAnalysis(
            status=STATUS_PARSE_FAILED, language=language, char_span=len(source),
            error_ratio=outcome.error_ratio, warnings=warnings,
        )

    normalizer = ASTNormalizer()
    normalized_root = normalizer.normalize(outcome.tree.root_node, outcome.source_bytes)
    features = extract_features(normalized_root)

    return CodeASTAnalysis(
        status=STATUS_COMPLETED,
        language=language,
        char_span=len(source),
        features=features,
        error_ratio=outcome.error_ratio,
        warnings=warnings,
    )


def compute_corpus_document_frequency(
    analyses: list[CodeASTAnalysis],
) -> tuple[Counter, int]:
    """Document frequency of each subtree digest across every analyzable
    segment in the batch, for rarity-aware weighting (Part 13 / 5A.4)."""
    df: Counter = Counter()
    corpus_size = 0
    for analysis in analyses:
        if analysis.status != STATUS_COMPLETED or analysis.features is None:
            continue
        corpus_size += 1
        seen = {fp.digest for fp in analysis.features.subtree_fingerprints}
        for digest in seen:
            df[digest] += 1
    return df, max(corpus_size, 1)


def _digest_weight(digest: str, df: Counter, corpus_size: int) -> float:
    """Rarity weight: common-to-everyone (boilerplate) subtrees approach 0;
    rare, distinctive subtrees approach a higher weight. Never negative."""
    frequency = df.get(digest, 1)
    return max(0.0, math.log((corpus_size + 1) / (frequency + 1)) + 1e-9)


def _cosine_similarity(counter_a: Counter, counter_b: Counter) -> float:
    if not counter_a or not counter_b:
        return 0.0
    keys = set(counter_a) | set(counter_b)
    dot = sum(counter_a.get(k, 0) * counter_b.get(k, 0) for k in keys)
    norm_a = math.sqrt(sum(v * v for v in counter_a.values()))
    norm_b = math.sqrt(sum(v * v for v in counter_b.values()))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _maximal_nonoverlapping_regions(
    fingerprints: list[SubtreeFingerprint],
) -> list[tuple[int, int, int]]:
    """Greedily pick the largest, non-overlapping matched subtrees so a big
    copied block isn't double-counted via all of its own sub-subtrees."""
    ordered = sorted(fingerprints, key=lambda fp: fp.node_count, reverse=True)
    selected: list[tuple[int, int, int]] = []
    for fp in ordered:
        overlaps = any(not (fp.end_byte <= s or fp.start_byte >= e) for s, e, _ in selected)
        if not overlaps:
            selected.append((fp.start_byte, fp.end_byte, fp.node_count))
    return selected


@dataclass
class ASTComparisonResult:
    status: str
    whole_program_similarity: float = 0.0
    partial_similarity: float = 0.0
    subtree_overlap: float = 0.0
    histogram_cosine: float = 0.0
    pairs_cosine: float = 0.0
    matched_subtree_count: int = 0
    matching_regions_a: list[tuple[int, int]] = field(default_factory=list)
    matching_regions_b: list[tuple[int, int]] = field(default_factory=list)
    coverage_a: float = 0.0
    coverage_b: float = 0.0
    warnings: list[str] = field(default_factory=list)


def compare_ast(
    analysis_a: CodeASTAnalysis,
    analysis_b: CodeASTAnalysis,
    corpus_df: Counter,
    corpus_size: int,
) -> ASTComparisonResult:
    if analysis_a.status != STATUS_COMPLETED or analysis_b.status != STATUS_COMPLETED:
        # A missing/failed branch is reported explicitly, never silently 0.
        status = STATUS_NOT_APPLICABLE
        if STATUS_PARSE_FAILED in (analysis_a.status, analysis_b.status):
            status = STATUS_PARSE_FAILED
        elif STATUS_UNSUPPORTED_LANGUAGE in (analysis_a.status, analysis_b.status):
            status = STATUS_UNSUPPORTED_LANGUAGE
        return ASTComparisonResult(status=status, warnings=["AST comparison skipped: " + status])

    fa, fb = analysis_a.features, analysis_b.features
    assert fa is not None and fb is not None

    multiset_a = Counter(fp.digest for fp in fa.subtree_fingerprints)
    multiset_b = Counter(fp.digest for fp in fb.subtree_fingerprints)
    size_by_digest: dict[str, int] = {}
    for fp in (*fa.subtree_fingerprints, *fb.subtree_fingerprints):
        size_by_digest[fp.digest] = fp.node_count

    shared = set(multiset_a) & set(multiset_b)

    def weighted_mass(multiset: Counter) -> float:
        return sum(
            _digest_weight(d, corpus_df, corpus_size) * count * size_by_digest[d]
            for d, count in multiset.items()
        )

    numerator = sum(
        _digest_weight(d, corpus_df, corpus_size)
        * min(multiset_a[d], multiset_b[d])
        * size_by_digest[d]
        for d in shared
    )
    denom = weighted_mass(multiset_a) + weighted_mass(multiset_b) - numerator
    subtree_overlap = (numerator / denom) if denom > 0 else 0.0
    subtree_overlap = max(0.0, min(1.0, subtree_overlap))

    # Subtree-digest overlap is precise but, by construction, every ancestor
    # subtree containing a single changed token stops matching — in a small
    # file that can poison most of the tree even though the program is
    # almost unchanged (Part 18 rule 11 requires the change to be reflected,
    # not that it erase the whole-program similarity). Node-type histogram
    # and parent-child-pair cosine similarity are comparatively insensitive
    # to one changed leaf, so blending them in keeps whole-program
    # similarity robust to small edits while subtree overlap still does the
    # heavy lifting against copy-paste and independently-written solutions
    # (Test G): two unrelated programs share common generic node shapes
    # (there are only so many statement kinds), so histogram/pair cosine
    # alone would overstate similarity; subtree overlap keeps that in check.
    histogram_cosine = _cosine_similarity(fa.node_type_histogram, fb.node_type_histogram)
    pairs_cosine = _cosine_similarity(fa.parent_child_pairs, fb.parent_child_pairs)
    whole_program_similarity = max(
        0.0,
        min(1.0, 0.5 * subtree_overlap + 0.3 * pairs_cosine + 0.2 * histogram_cosine),
    )

    shared_fps_a = [fp for fp in fa.subtree_fingerprints if fp.digest in shared]
    shared_fps_b = [fp for fp in fb.subtree_fingerprints if fp.digest in shared]
    regions_a = _maximal_nonoverlapping_regions(shared_fps_a)
    regions_b = _maximal_nonoverlapping_regions(shared_fps_b)

    matched_chars_a = sum(e - s for s, e, _ in regions_a)
    matched_chars_b = sum(e - s for s, e, _ in regions_b)
    coverage_a = min(1.0, matched_chars_a / analysis_a.char_span) if analysis_a.char_span else 0.0
    coverage_b = min(1.0, matched_chars_b / analysis_b.char_span) if analysis_b.char_span else 0.0
    partial_similarity = (coverage_a + coverage_b) / 2.0

    return ASTComparisonResult(
        status=STATUS_COMPLETED,
        whole_program_similarity=whole_program_similarity,
        partial_similarity=partial_similarity,
        subtree_overlap=subtree_overlap,
        histogram_cosine=histogram_cosine,
        pairs_cosine=pairs_cosine,
        matched_subtree_count=len(shared),
        matching_regions_a=[(s, e) for s, e, _ in regions_a],
        matching_regions_b=[(s, e) for s, e, _ in regions_b],
        coverage_a=coverage_a,
        coverage_b=coverage_b,
    )


__all__ = [
    "CodeASTAnalysis",
    "ASTComparisonResult",
    "analyze_code_segment",
    "compute_corpus_document_frequency",
    "compare_ast",
    "STATUS_COMPLETED",
    "STATUS_UNSUPPORTED_LANGUAGE",
    "STATUS_PARSE_FAILED",
    "STATUS_NOT_APPLICABLE",
]
