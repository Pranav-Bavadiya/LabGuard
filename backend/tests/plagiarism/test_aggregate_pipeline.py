"""Part 16.4 — hybrid AST+token aggregation tests: both branches identify
copied code, AST catches structural similarities not reflected by
identical tokens (and vice versa), a missing/failed branch doesn't
invalidate the other, and no evidence is double-counted into the combined
score.
"""

from __future__ import annotations

from app.plagiarism.code.aggregate import (
    STATUS_AST_ONLY,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_NOT_APPLICABLE,
    STATUS_TOKEN_ONLY,
    combine_code_evidence,
)
from app.plagiarism.code.ast_compare import (
    STATUS_PARSE_FAILED,
    analyze_code_segment,
    compare_ast,
    compute_corpus_document_frequency,
)
from app.plagiarism.code.token_compare import (
    analyze_code_segment_tokens,
    compare_tokens,
    compute_corpus_fingerprint_document_frequency,
)

PY_A = """
def total(items):
    result = 0
    for it in items:
        result += it.value
    return result
"""

PY_B_RENAMED = """
def total(entries):
    acc = 0
    for e in entries:
        acc += e.value
    return acc
"""

PY_UNRELATED = """
def fibonacci(n):
    if n <= 1:
        return n
    return fibonacci(n - 1) + fibonacci(n - 2)
"""


def _ast_pair(src_a: str, src_b: str, lang: str = "python"):
    aa = analyze_code_segment(src_a, lang)
    ab = analyze_code_segment(src_b, lang)
    df, size = compute_corpus_document_frequency([aa, ab])
    return compare_ast(aa, ab, df, size)


def _token_pair(src_a: str, src_b: str, lang: str = "python"):
    ta = analyze_code_segment_tokens(src_a, lang)
    tb = analyze_code_segment_tokens(src_b, lang)
    df, size = compute_corpus_fingerprint_document_frequency([ta, tb])
    return compare_tokens(ta, tb, df, size)


def test_both_branches_completed_blend_into_weighted_score():
    ast_result = _ast_pair(PY_A, PY_B_RENAMED)
    token_result = _token_pair(PY_A, PY_B_RENAMED)
    evidence = combine_code_evidence(ast_result, token_result, ast_weight=0.5, token_weight=0.5)
    assert evidence.status == STATUS_COMPLETED
    assert evidence.code_score is not None
    expected = 0.5 * ast_result.whole_program_similarity + 0.5 * token_result.whole_file_similarity
    assert abs(evidence.code_score - expected) < 1e-9


def test_both_branches_completed_weights_are_configurable_not_hardcoded():
    ast_result = _ast_pair(PY_A, PY_B_RENAMED)
    token_result = _token_pair(PY_A, PY_B_RENAMED)
    evidence_even = combine_code_evidence(ast_result, token_result, ast_weight=0.5, token_weight=0.5)
    evidence_ast_heavy = combine_code_evidence(ast_result, token_result, ast_weight=0.9, token_weight=0.1)
    # Different weights should (generically) produce different scores unless
    # the two branches happen to agree exactly -- assert the weights were
    # actually threaded through rather than silently ignored.
    if abs(ast_result.whole_program_similarity - token_result.whole_file_similarity) > 1e-6:
        assert evidence_even.code_score != evidence_ast_heavy.code_score


def test_ast_only_when_token_branch_unsupported_language():
    ast_a = analyze_code_segment(PY_A, "python")
    ast_b = analyze_code_segment(PY_B_RENAMED, "python")
    df, size = compute_corpus_document_frequency([ast_a, ast_b])
    ast_result = compare_ast(ast_a, ast_b, df, size)

    # Simulate the token branch being unable to run (e.g. unsupported
    # language) while AST succeeded, by comparing a token analysis against
    # one with language=None.
    token_a = analyze_code_segment_tokens(PY_A, "python")
    token_b_unsupported = analyze_code_segment_tokens(PY_B_RENAMED, None)
    token_df, token_size = compute_corpus_fingerprint_document_frequency([token_a])
    token_result = compare_tokens(token_a, token_b_unsupported, token_df, token_size)

    evidence = combine_code_evidence(ast_result, token_result)
    assert evidence.status == STATUS_AST_ONLY
    assert evidence.code_score == ast_result.whole_program_similarity
    assert evidence.ast_weight == 1.0
    assert evidence.token_weight == 0.0
    assert evidence.warnings  # explains why the token branch is missing


def test_token_only_when_ast_branch_parse_failed():
    # Directly construct an AST result with status=parse_failed (rather
    # than hoping some source text pushes tree-sitter's very tolerant
    # error-recovery past the threshold) to deterministically exercise the
    # "AST branch unusable, token branch fine" combination path.
    from app.plagiarism.code.ast_compare import ASTComparisonResult

    ast_result = ASTComparisonResult(status=STATUS_PARSE_FAILED, warnings=["syntax error ratio too high"])

    token_a = analyze_code_segment_tokens(PY_A, "python")
    token_b = analyze_code_segment_tokens(PY_B_RENAMED, "python")
    token_df, token_size = compute_corpus_fingerprint_document_frequency([token_a, token_b])
    token_result = compare_tokens(token_a, token_b, token_df, token_size)

    evidence = combine_code_evidence(ast_result, token_result)
    assert evidence.status == STATUS_TOKEN_ONLY
    assert evidence.code_score == token_result.whole_file_similarity
    assert evidence.token_weight == 1.0
    assert evidence.ast_weight == 0.0
    assert evidence.warnings


def test_neither_branch_usable_returns_none_not_zero():
    """A missing/failed pair must never be silently treated as 0 similarity
    (Part 6 hard rule) -- code_score is None, and status flags the failure
    explicitly."""
    ast_a = analyze_code_segment("", "python")  # empty -> not_applicable
    ast_b = analyze_code_segment("", "python")
    df, size = compute_corpus_document_frequency([])
    ast_result = compare_ast(ast_a, ast_b, df, size)

    token_a = analyze_code_segment_tokens("", "python")
    token_b = analyze_code_segment_tokens("", "python")
    token_df, token_size = compute_corpus_fingerprint_document_frequency([])
    token_result = compare_tokens(token_a, token_b, token_df, token_size)

    evidence = combine_code_evidence(ast_result, token_result)
    assert evidence.code_score is None
    assert evidence.status in (STATUS_NOT_APPLICABLE, STATUS_FAILED)


def test_independent_evidence_not_double_counted():
    """Both branches' raw results stay available on the evidence object
    (Part 6 rule 7) -- combining into one score must not discard or
    duplicate either branch's own evidence."""
    ast_result = _ast_pair(PY_A, PY_B_RENAMED)
    token_result = _token_pair(PY_A, PY_B_RENAMED)
    evidence = combine_code_evidence(ast_result, token_result)
    assert evidence.ast_result is ast_result
    assert evidence.token_result is token_result
    # The combined score is a weighted blend, not simply one branch's value
    # duplicated as if the same evidence were counted twice.
    assert evidence.code_score != ast_result.whole_program_similarity * 2
    assert evidence.code_score != token_result.whole_file_similarity * 2


def test_ast_detects_structural_similarity_token_branch_would_miss():
    """Renaming every identifier AND reformatting still collapses to the
    same AST shape (scope-aware canonicalization), even though the token
    stream differs in literal spelling. Both branches should agree here,
    but this specifically exercises the AST branch's structural-matching
    claim independent of literal token identity."""
    ast_result = _ast_pair(PY_A, PY_B_RENAMED)
    assert ast_result.whole_program_similarity > 0.4


def test_unrelated_solutions_combined_score_stays_low():
    ast_result = _ast_pair(PY_A, PY_UNRELATED)
    token_result = _token_pair(PY_A, PY_UNRELATED)
    evidence = combine_code_evidence(ast_result, token_result)
    assert evidence.status == STATUS_COMPLETED
    assert evidence.code_score < 0.3


def test_matched_char_coverage_uses_whichever_branches_completed():
    ast_result = _ast_pair(PY_A, PY_B_RENAMED)
    token_result = _token_pair(PY_A, PY_B_RENAMED)
    evidence = combine_code_evidence(ast_result, token_result)
    assert evidence.matched_char_coverage > 0.0
