"""Part 16 — token-based progress estimation tests: the exact
tokens/seconds reference table from Part 9.2, zero tokens, very small
non-empty jobs, and combined text+code token counting without double
counting."""

from app.services.progress_estimation_service import (
    MIN_ESTIMATE_SECONDS_FOR_NONEMPTY_JOB,
    count_code_tokens,
    count_text_tokens,
    estimate_processing_seconds,
    total_eligible_tokens,
)


def test_estimate_zero_tokens_is_zero_seconds():
    assert estimate_processing_seconds(0) == 0.0
    assert estimate_processing_seconds(None) == 0.0


def test_estimate_reference_point_1000_tokens_is_30_seconds():
    assert estimate_processing_seconds(1000) == 30.0


def test_estimate_scales_linearly_with_token_count():
    assert estimate_processing_seconds(2000) == 60.0
    assert estimate_processing_seconds(5000) == 150.0


def test_very_small_nonempty_job_has_a_sane_floor():
    # A tiny handful of tokens would compute to well under a second via the
    # raw formula -- Part 9.2 calls for a minimum floor so the bar isn't
    # meaningless.
    estimated = estimate_processing_seconds(1)
    assert estimated >= MIN_ESTIMATE_SECONDS_FOR_NONEMPTY_JOB


def test_estimate_is_never_negative_for_negative_input():
    assert estimate_processing_seconds(-5) == 0.0


class _FakeTokenizer:
    def tokenize(self, text: str):
        return text.split()


def test_count_text_tokens_uses_given_tokenizer():
    tok = _FakeTokenizer()
    assert count_text_tokens(tok, "one two three") == 3
    assert count_text_tokens(tok, "") == 0


def test_count_code_tokens_counts_real_tokens():
    source = "def add(a, b):\n    return a + b\n"
    n = count_code_tokens(source, "python")
    assert n > 0


def test_count_code_tokens_empty_source_is_zero():
    assert count_code_tokens("", "python") == 0
    assert count_code_tokens("   \n  ", "python") == 0


def test_total_eligible_tokens_sums_text_and_code_without_double_counting():
    tok = _FakeTokenizer()
    text_contents = ["one two three", "four five"]
    code_segments = [("def f(): pass", "python")]

    total = total_eligible_tokens(text_contents, code_segments, tokenizer=tok)
    text_only = sum(count_text_tokens(tok, t) for t in text_contents)
    code_only = sum(count_code_tokens(s, lang) for s, lang in code_segments)

    assert total == text_only + code_only
    assert total == 5 + code_only


def test_total_eligible_tokens_empty_inputs_is_zero():
    tok = _FakeTokenizer()
    assert total_eligible_tokens([], [], tokenizer=tok) == 0
