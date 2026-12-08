"""Professor-configurable plagiarism parameter weights (ZIP-submission spec
Part 6). These apply to one specific detection execution only -- never a
permanent global configuration (Part 6 opening paragraph) -- so they are
always passed explicitly on the run-detection request rather than stored as
account/assignment defaults.
"""

from __future__ import annotations

from pydantic import Field, model_validator

from .base_schema import APIModel


class TextWeights(APIModel):
    """Part 6.1: three sliders, each 0-100, that must sum to exactly 100."""

    gst_coverage: int = Field(default=50, ge=0, le=100)
    pos_similarity: int = Field(default=30, ge=0, le=100)
    style_divergence: int = Field(default=20, ge=0, le=100)

    @model_validator(mode="after")
    def _check_total(self) -> "TextWeights":
        total = self.gst_coverage + self.pos_similarity + self.style_divergence
        if total != 100:
            raise ValueError(
                f"Text plagiarism weights must sum to 100 (got {total}: "
                f"GST_coverage={self.gst_coverage}, POS_similarity={self.pos_similarity}, "
                f"StyleDivergence={self.style_divergence})"
            )
        return self

    def as_fractions(self) -> tuple[float, float, float]:
        """Convert percentage weights to the [0, 1] fractional weights the
        detection pipeline consumes (Part 6.4: "Convert percentage weights
        to fractional weights during calculation")."""
        return (
            self.gst_coverage / 100.0,
            self.pos_similarity / 100.0,
            self.style_divergence / 100.0,
        )


class CodeWeights(APIModel):
    """Part 6.2: two sliders, each 0-100, that must sum to exactly 100."""

    ast_score: int = Field(default=60, ge=0, le=100)
    token_score: int = Field(default=40, ge=0, le=100)

    @model_validator(mode="after")
    def _check_total(self) -> "CodeWeights":
        total = self.ast_score + self.token_score
        if total != 100:
            raise ValueError(
                f"Code plagiarism weights must sum to 100 (got {total}: "
                f"ASTScore={self.ast_score}, TokenScore={self.token_score})"
            )
        return self

    def as_fractions(self) -> tuple[float, float]:
        return (self.ast_score / 100.0, self.token_score / 100.0)


__all__ = ["TextWeights", "CodeWeights"]
