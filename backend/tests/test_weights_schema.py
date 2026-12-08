"""Part 16 — professor-configurable weight validation tests: defaults,
sum-to-100 enforcement for both text and code weights, and that these are
purely execution-scoped (no persistence behavior baked into the schema
itself -- that's exercised separately in test_detection_orchestration.py)."""

import pytest
from pydantic import ValidationError

from app.db.schemas.weights_schema import CodeWeights, TextWeights


def test_text_weights_defaults_match_spec_recommended_50_30_20():
    w = TextWeights()
    assert (w.gst_coverage, w.pos_similarity, w.style_divergence) == (50, 30, 20)
    assert w.as_fractions() == (0.5, 0.3, 0.2)


def test_code_weights_defaults_match_spec_recommended_60_40():
    w = CodeWeights()
    assert (w.ast_score, w.token_score) == (60, 40)
    assert w.as_fractions() == (0.6, 0.4)


def test_text_weights_must_sum_to_exactly_100():
    with pytest.raises(ValidationError):
        TextWeights(gst_coverage=50, pos_similarity=30, style_divergence=30)


def test_text_weights_accepts_valid_custom_split():
    w = TextWeights(gst_coverage=70, pos_similarity=20, style_divergence=10)
    assert w.as_fractions() == (0.7, 0.2, 0.1)


def test_code_weights_must_sum_to_exactly_100():
    with pytest.raises(ValidationError):
        CodeWeights(ast_score=50, token_score=40)


def test_code_weights_accepts_valid_custom_split():
    w = CodeWeights(ast_score=30, token_score=70)
    assert w.as_fractions() == (0.3, 0.7)


def test_text_weights_rejects_out_of_range_values():
    with pytest.raises(ValidationError):
        TextWeights(gst_coverage=150, pos_similarity=-30, style_divergence=-20)


def test_code_weights_rejects_negative_values():
    with pytest.raises(ValidationError):
        CodeWeights(ast_score=-10, token_score=110)
