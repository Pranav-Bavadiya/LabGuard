"""Token-based processing-time estimation (Part 9).

Kept as one small, isolated, reusable utility (per Part 9.2: "do not
hardcode the calculation in multiple services") so the 1,000-tokens≈30s
reference rate can be recalibrated later from one place.
"""

from __future__ import annotations

import math

# Reference calibration point (Part 9.2): 1,000 tokens ≈ 30 seconds.
TOKENS_PER_REFERENCE_UNIT = 1000
SECONDS_PER_REFERENCE_UNIT = 30.0

# A very small non-empty job still needs a sane floor so the progress bar
# isn't meaningless (Part 9.2 "minimum estimate for very small non-empty
# jobs").
MIN_ESTIMATE_SECONDS_FOR_NONEMPTY_JOB = 5.0


def estimate_processing_seconds(total_tokens: int) -> float:
    """EstimatedSeconds = (TotalTokens / 1000) * 30, Part 9.2's exact
    formula, with explicit handling for the edge cases Part 9.2 calls out.
    """
    if total_tokens is None or total_tokens <= 0:
        return 0.0

    estimated = (total_tokens / TOKENS_PER_REFERENCE_UNIT) * SECONDS_PER_REFERENCE_UNIT
    if estimated < MIN_ESTIMATE_SECONDS_FOR_NONEMPTY_JOB:
        estimated = MIN_ESTIMATE_SECONDS_FOR_NONEMPTY_JOB

    # Round to the nearest second -- sub-second precision is meaningless
    # for a UI progress bar and makes the estimate look falsely precise.
    return float(math.ceil(estimated))


def count_text_tokens(tokenizer, text: str) -> int:
    """Reuse the EXISTING text-pipeline tokenizer (Part 9.1: "Reuse the
    existing tokenization mechanisms wherever possible") rather than
    introducing a separate tokenization implementation merely for
    estimating time (Part 9.1 explicit rule)."""
    if not text:
        return 0
    try:
        return len(tokenizer.tokenize(text))
    except Exception:
        # Never let a tokenization hiccup during *estimation* abort the
        # whole job -- fall back to a conservative whitespace count.
        return len(text.split())


def count_code_tokens(source: str, language: str | None) -> int:
    """Reuse the existing code-pipeline tokenizer (tree-sitter-based) for
    code segments, matching Part 9.1's "use the appropriate existing
    tokenization mechanism for each pipeline"."""
    if not source or not source.strip():
        return 0
    try:
        from ..plagiarism.code.tokenizer import tokenize

        return len(tokenize(source, language))
    except Exception:
        return len(source.split())


def total_eligible_tokens(
    text_contents: list[str],
    code_segments: list[tuple[str, str | None]],
    *,
    tokenizer=None,
) -> int:
    """Sum tokens across every eligible text content string and every
    (source, language) code segment for one detection-job execution,
    without counting the same content twice (Part 9.1 "Avoid counting the
    same content multiple times").

    ``text_contents``/``code_segments`` should already be de-duplicated by
    the caller at the segment level (each text Document's content and each
    SegmentedDocument's code segments are each counted exactly once).
    """
    total = 0

    if tokenizer is None:
        from ..pipeline.preprocessing.tokenizer import Tokenizer

        tokenizer = Tokenizer()

    for text in text_contents:
        total += count_text_tokens(tokenizer, text)

    for source, language in code_segments:
        total += count_code_tokens(source, language)

    return total


__all__ = [
    "TOKENS_PER_REFERENCE_UNIT",
    "SECONDS_PER_REFERENCE_UNIT",
    "MIN_ESTIMATE_SECONDS_FOR_NONEMPTY_JOB",
    "estimate_processing_seconds",
    "count_text_tokens",
    "count_code_tokens",
    "total_eligible_tokens",
]
