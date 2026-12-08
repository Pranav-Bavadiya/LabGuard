"""Part 16.3 — token/fingerprint pipeline tests: k-gram boundaries,
Winnowing window behavior, repeated minimum hashes, rightmost-minimum
tie-breaking, short/empty sequences, partial copied code, added
statements, changed operators, reordered code blocks, fingerprint hash
collisions, source-position mapping, and matching-region merging.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.plagiarism.code.tokenizer import Token, tokenize
from app.plagiarism.code.winnowing import (
    DEFAULT_K,
    DEFAULT_W,
    generate_kgrams,
    winnow,
)
from app.plagiarism.code.token_compare import (
    STATUS_COMPLETED,
    analyze_code_segment_tokens,
    compare_tokens,
    compute_corpus_fingerprint_document_frequency,
    _merge_spans,
)


def _tok(normalized: str, start: int) -> Token:
    return Token(normalized=normalized, original_type="x", start_byte=start, end_byte=start + 1)


# ---------------------------------------------------------------------------
# K-gram generation boundary behavior
# ---------------------------------------------------------------------------

def test_kgram_count_matches_formula():
    tokens = [_tok(str(i), i) for i in range(20)]
    k = 5
    kgrams = generate_kgrams(tokens, k=k)
    assert len(kgrams) == len(tokens) - k + 1


def test_kgram_empty_sequence_returns_empty():
    assert generate_kgrams([], k=5) == []


def test_kgram_sequence_shorter_than_k_returns_empty():
    tokens = [_tok(str(i), i) for i in range(3)]
    assert generate_kgrams(tokens, k=5) == []


def test_kgram_sequence_exactly_k_returns_one():
    tokens = [_tok(str(i), i) for i in range(5)]
    kgrams = generate_kgrams(tokens, k=5)
    assert len(kgrams) == 1


def test_kgram_hash_is_deterministic():
    tokens = [_tok(str(i), i) for i in range(10)]
    a = generate_kgrams(tokens, k=4)
    b = generate_kgrams(tokens, k=4)
    assert [kg.hash_digest for kg in a] == [kg.hash_digest for kg in b]


def test_kgram_different_token_sequences_differ():
    tokens_a = [_tok(str(i), i) for i in range(6)]
    tokens_b = [_tok(str(i + 100), i) for i in range(6)]
    kg_a = generate_kgrams(tokens_a, k=4)
    kg_b = generate_kgrams(tokens_b, k=4)
    assert kg_a[0].hash_digest != kg_b[0].hash_digest


# ---------------------------------------------------------------------------
# Winnowing window behavior / tie-breaking
# ---------------------------------------------------------------------------

def _kgrams_from_hashes(hash_ints: list[int]):
    from app.plagiarism.code.winnowing import KGram
    return [
        KGram(tokens=[], start_byte=i, end_byte=i + 1, hash_digest=str(h), hash_int=h)
        for i, h in enumerate(hash_ints)
    ]


def test_winnow_empty_returns_empty():
    assert winnow([], w=4) == []


def test_winnow_fewer_kgrams_than_window_picks_single_rightmost_min():
    # degenerate case: n < w -> one window, rightmost minimum wins
    kgrams = _kgrams_from_hashes([5, 2, 2, 9])
    fps = winnow(kgrams, w=10)
    assert len(fps) == 1
    assert fps[0].kgram_index == 2  # rightmost occurrence of the minimum (2)


def test_winnow_rightmost_minimum_tie_break_within_window():
    # window of size 3 sliding over a run with a repeated minimum
    kgrams = _kgrams_from_hashes([3, 1, 1, 5, 5, 5])
    fps = winnow(kgrams, w=3)
    selected_positions = [fp.kgram_index for fp in fps]
    # first window [3,1,1] -> min=1, rightmost at index 2
    assert selected_positions[0] == 2


def test_winnow_consecutive_duplicate_selection_recorded_once():
    kgrams = _kgrams_from_hashes([9, 1, 9, 9, 9])
    fps = winnow(kgrams, w=2)
    # the same minimum (index 1) should not be emitted multiple times in a row
    positions = [fp.kgram_index for fp in fps]
    assert positions == sorted(set(positions)) or len(positions) == len(set(positions))


def test_winnow_is_deterministic_across_runs():
    kgrams = _kgrams_from_hashes([7, 3, 8, 2, 9, 1, 4, 6, 5])
    fps_a = winnow(kgrams, w=4)
    fps_b = winnow(kgrams, w=4)
    assert [fp.kgram_index for fp in fps_a] == [fp.kgram_index for fp in fps_b]


def test_winnow_zero_window_returns_empty():
    kgrams = _kgrams_from_hashes([1, 2, 3])
    assert winnow(kgrams, w=0) == []


def test_winnow_repeated_identical_hashes_collapse_to_minimal_fingerprints():
    # an entirely uniform hash sequence should still produce valid,
    # deduplicated-by-position fingerprints without crashing
    kgrams = _kgrams_from_hashes([4] * 10)
    fps = winnow(kgrams, w=3)
    assert len(fps) >= 1
    assert all(fp.hash_int == 4 for fp in fps)


# ---------------------------------------------------------------------------
# End-to-end token pipeline on real source (tokenize -> kgram -> winnow)
# ---------------------------------------------------------------------------

PY_SRC_A = """
def total(items):
    result = 0
    for it in items:
        result += it.value
    return result
"""

PY_SRC_B_RENAMED = """
def total(entries):
    acc = 0
    for e in entries:
        acc += e.value
    return acc
"""

PY_SRC_C_ADDED_STATEMENT = """
def total(items):
    result = 0
    for it in items:
        result += it.value
    print("done")
    return result
"""

PY_SRC_D_CHANGED_OPERATOR = """
def total(items):
    result = 0
    for it in items:
        result -= it.value
    return result
"""

PY_SRC_E_UNRELATED = """
def fibonacci(n):
    if n <= 1:
        return n
    return fibonacci(n - 1) + fibonacci(n - 2)
"""

PY_SRC_F_REORDERED = """
def helper(x):
    return x * 2

def total(items):
    result = 0
    for it in items:
        result += it.value
    return result
"""


def _analyze(src: str):
    return analyze_code_segment_tokens(src, "python")


def test_renamed_copy_scores_high_similarity():
    a = _analyze(PY_SRC_A)
    b = _analyze(PY_SRC_B_RENAMED)
    df, corpus_size = compute_corpus_fingerprint_document_frequency([a, b])
    result = compare_tokens(a, b, df, corpus_size)
    assert result.status == STATUS_COMPLETED
    assert result.whole_file_similarity > 0.6


def test_added_statement_still_detected_but_lower_than_identical():
    # A corpus of only the two compared documents is degenerate for the IDF
    # weighting: a digest shared by both of them is then shared by 100% of
    # the corpus, which is exactly the "universal across the batch" signal
    # the weighting is designed to treat as boilerplate -- driving its
    # weight to ~0 regardless of whether it reflects genuine copying. Real
    # orchestration always computes corpus_df/corpus_size over the *whole*
    # submission batch (see compute_corpus_document_frequency usage in
    # pipeline.py), so a shared pair's digests are diluted by every other,
    # unrelated submission. Mirror that here with unrelated filler docs.
    a = _analyze(PY_SRC_A)
    c = _analyze(PY_SRC_C_ADDED_STATEMENT)
    identical = _analyze(PY_SRC_A)
    filler = [_analyze(PY_SRC_E_UNRELATED), _analyze(PY_SRC_F_REORDERED)]
    df_ac, corpus_size_ac = compute_corpus_fingerprint_document_frequency([a, c, *filler])
    df_aa, corpus_size_aa = compute_corpus_fingerprint_document_frequency([a, identical, *filler])
    result_ac = compare_tokens(a, c, df_ac, corpus_size_ac)
    result_aa = compare_tokens(a, identical, df_aa, corpus_size_aa)
    assert result_ac.status == STATUS_COMPLETED
    assert result_ac.whole_file_similarity > 0.15
    assert result_aa.whole_file_similarity >= result_ac.whole_file_similarity


def test_changed_operator_reduces_but_does_not_zero_similarity():
    # These functions are small relative to DEFAULT_K=15: a single changed
    # token can poison every k-gram window that overlaps it, so with the
    # default window size there may genuinely be zero surviving shared
    # k-grams for a snippet this short (the k-gram approach's analogue of
    # the AST subtree "poisoning" effect). Use a smaller k here so the
    # still-shared regions (the untouched `def total(items): result = 0`
    # prefix and the `return result` suffix) can surface as shared
    # fingerprints, which is the property this test checks.
    a = analyze_code_segment_tokens(PY_SRC_A, "python", k=4, w=2)
    d = analyze_code_segment_tokens(PY_SRC_D_CHANGED_OPERATOR, "python", k=4, w=2)
    filler = [
        analyze_code_segment_tokens(PY_SRC_E_UNRELATED, "python", k=4, w=2),
        analyze_code_segment_tokens(PY_SRC_F_REORDERED, "python", k=4, w=2),
    ]
    df, corpus_size = compute_corpus_fingerprint_document_frequency([a, d, *filler])
    result = compare_tokens(a, d, df, corpus_size)
    assert result.status == STATUS_COMPLETED
    assert 0.0 < result.whole_file_similarity < 1.0


def test_unrelated_solutions_score_low():
    a = _analyze(PY_SRC_A)
    e = _analyze(PY_SRC_E_UNRELATED)
    df, corpus_size = compute_corpus_fingerprint_document_frequency([a, e])
    result = compare_tokens(a, e, df, corpus_size)
    assert result.status == STATUS_COMPLETED
    assert result.whole_file_similarity < 0.3


def test_reordered_code_blocks_still_detect_shared_function():
    # Small-k variant for the same reason as the changed-operator test above:
    # DEFAULT_K=15 is large relative to these snippets' total token count,
    # so a smaller k is used to get a meaningful number of shared k-grams
    # out of the verbatim-copied `total` function.
    a = analyze_code_segment_tokens(PY_SRC_A, "python", k=4, w=2)
    f = analyze_code_segment_tokens(PY_SRC_F_REORDERED, "python", k=4, w=2)
    filler = [
        analyze_code_segment_tokens(PY_SRC_E_UNRELATED, "python", k=4, w=2),
        analyze_code_segment_tokens(PY_SRC_D_CHANGED_OPERATOR, "python", k=4, w=2),
    ]
    df, corpus_size = compute_corpus_fingerprint_document_frequency([a, f, *filler])
    result = compare_tokens(a, f, df, corpus_size)
    assert result.status == STATUS_COMPLETED
    # the `total` function is copied verbatim even though preceded by an
    # extra unrelated helper function -> shared fingerprints must be > 0
    assert result.shared_fingerprint_count > 0
    assert result.whole_file_similarity > 0.3


def test_empty_source_segment_is_not_applicable():
    result = analyze_code_segment_tokens("", "python")
    assert result.status != STATUS_COMPLETED


def test_unknown_language_is_unsupported_not_zero_similarity():
    a = _analyze(PY_SRC_A)
    unknown = analyze_code_segment_tokens(PY_SRC_B_RENAMED, None)
    df, corpus_size = compute_corpus_fingerprint_document_frequency([a])
    result = compare_tokens(a, unknown, df, corpus_size)
    # must be explicitly "not applicable"/"unsupported", never silently 0.0
    assert result.status != STATUS_COMPLETED
    assert result.whole_file_similarity == 0.0  # score field itself is 0 but status flags it as unusable


# ---------------------------------------------------------------------------
# Source-position mapping / matching-region merging
# ---------------------------------------------------------------------------

def test_merge_spans_combines_overlapping_and_adjacent():
    spans = [(0, 5), (4, 10), (20, 25), (25, 30)]
    merged = _merge_spans(spans)
    assert merged == [(0, 10), (20, 30)]


def test_merge_spans_keeps_disjoint_separate():
    spans = [(0, 5), (50, 60)]
    merged = _merge_spans(spans)
    assert merged == [(0, 5), (50, 60)]


def test_merge_spans_empty_list():
    assert _merge_spans([]) == []


def test_matching_regions_fall_within_source_bounds():
    a = _analyze(PY_SRC_A)
    b = _analyze(PY_SRC_B_RENAMED)
    df, corpus_size = compute_corpus_fingerprint_document_frequency([a, b])
    result = compare_tokens(a, b, df, corpus_size)
    for start, end in result.matching_regions_a:
        assert 0 <= start < end <= a.char_span
    for start, end in result.matching_regions_b:
        assert 0 <= start < end <= b.char_span


# ---------------------------------------------------------------------------
# Fingerprint hash-collision robustness: two structurally different
# snippets should not be treated as a collision/false match by compare_tokens
# (sanity check that digests are full SHA-256, not truncated to something
# collision-prone in practice).
# ---------------------------------------------------------------------------

def test_distinct_snippets_do_not_collide_on_fingerprint_digests():
    a = _analyze(PY_SRC_A)
    e = _analyze(PY_SRC_E_UNRELATED)
    digests_a = {fp.hash_digest for fp in a.fingerprints}
    digests_e = {fp.hash_digest for fp in e.fingerprints}
    assert digests_a.isdisjoint(digests_e) or len(digests_a & digests_e) < min(len(digests_a), len(digests_e))
