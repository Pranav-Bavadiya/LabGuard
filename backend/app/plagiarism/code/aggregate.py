"""Part 6 — combine AST and token-fingerprint evidence into one CodeScore
for a pair of code segments.

Both branches keep independent evidence (Part 6 rule 7): nothing here
collapses AST and token results into a single opaque number without also
keeping the two inputs available on ``CodeComparisonEvidence`` for the
report to explain *why* a pair scored the way it did.

Hard rules enforced here (Part 6 / Part 18):
- A missing/failed branch is never silently treated as zero similarity —
  ``code_score`` is ``None`` when nothing is usable, not ``0.0``.
- If only one branch is usable, that branch's score is used directly and
  the status says so explicitly.
- Weights are configurable, not hardcoded magic numbers baked into call
  sites (Part 18 rule 7).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .ast_compare import ASTComparisonResult
from .ast_compare import STATUS_COMPLETED as AST_COMPLETED
from .token_compare import STATUS_COMPLETED as TOKEN_COMPLETED
from .token_compare import TokenComparisonResult

DEFAULT_AST_WEIGHT = 0.5
DEFAULT_TOKEN_WEIGHT = 0.5

STATUS_COMPLETED = "completed"
STATUS_AST_ONLY = "completed_ast_only"
STATUS_TOKEN_ONLY = "completed_token_only"
STATUS_FAILED = "failed"
STATUS_NOT_APPLICABLE = "not_applicable"


@dataclass
class CodeComparisonEvidence:
    status: str
    code_score: float | None  # None when no usable evidence exists at all
    ast_result: ASTComparisonResult
    token_result: TokenComparisonResult
    ast_weight: float
    token_weight: float
    warnings: list[str] = field(default_factory=list)

    @property
    def matched_char_coverage(self) -> float:
        """Best-effort directional coverage estimate, combining whichever
        branch(es) produced matching regions, for weighting at the
        submission level."""
        coverages = []
        if self.ast_result.status == AST_COMPLETED:
            coverages.append(max(self.ast_result.coverage_a, self.ast_result.coverage_b))
        if self.token_result.status == TOKEN_COMPLETED:
            coverages.append(max(self.token_result.coverage_a, self.token_result.coverage_b))
        return max(coverages) if coverages else 0.0


def combine_code_evidence(
    ast_result: ASTComparisonResult,
    token_result: TokenComparisonResult,
    ast_weight: float = DEFAULT_AST_WEIGHT,
    token_weight: float = DEFAULT_TOKEN_WEIGHT,
) -> CodeComparisonEvidence:
    ast_ok = ast_result.status == AST_COMPLETED
    token_ok = token_result.status == TOKEN_COMPLETED

    if ast_ok and token_ok:
        total_weight = ast_weight + token_weight
        if total_weight <= 0:
            total_weight = 1.0
        code_score = (
            ast_weight * ast_result.whole_program_similarity
            + token_weight * token_result.whole_file_similarity
        ) / total_weight
        return CodeComparisonEvidence(
            status=STATUS_COMPLETED,
            code_score=code_score,
            ast_result=ast_result,
            token_result=token_result,
            ast_weight=ast_weight,
            token_weight=token_weight,
        )

    if ast_ok and not token_ok:
        return CodeComparisonEvidence(
            status=STATUS_AST_ONLY,
            code_score=ast_result.whole_program_similarity,
            ast_result=ast_result,
            token_result=token_result,
            ast_weight=1.0,
            token_weight=0.0,
            warnings=["token branch unavailable: " + "; ".join(token_result.warnings)],
        )

    if token_ok and not ast_ok:
        return CodeComparisonEvidence(
            status=STATUS_TOKEN_ONLY,
            code_score=token_result.whole_file_similarity,
            ast_result=ast_result,
            token_result=token_result,
            ast_weight=0.0,
            token_weight=1.0,
            warnings=["AST branch unavailable: " + "; ".join(ast_result.warnings)],
        )

    # Neither branch produced usable evidence.
    status = STATUS_NOT_APPLICABLE
    if STATUS_FAILED in (ast_result.status, token_result.status) or "parse_failed" in (
        ast_result.status, token_result.status,
    ):
        status = STATUS_FAILED
    return CodeComparisonEvidence(
        status=status,
        code_score=None,
        ast_result=ast_result,
        token_result=token_result,
        ast_weight=0.0,
        token_weight=0.0,
        warnings=["no usable AST or token evidence for this code segment pair"],
    )


__all__ = [
    "CodeComparisonEvidence",
    "combine_code_evidence",
    "DEFAULT_AST_WEIGHT",
    "DEFAULT_TOKEN_WEIGHT",
    "STATUS_COMPLETED",
    "STATUS_AST_ONLY",
    "STATUS_TOKEN_ONLY",
    "STATUS_FAILED",
    "STATUS_NOT_APPLICABLE",
]
