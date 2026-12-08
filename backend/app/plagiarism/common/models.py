"""Shared data models for the single-file document processing architecture.

These models represent the internal representation of ONE uploaded student
file: its raw extracted blocks (pages / paragraphs / the whole file) and the
text/code segments produced from those blocks. They never represent separate
student submissions — a single uploaded file always maps to exactly one
parent submission/document id, per the current single-file scope.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class SegmentType(str, Enum):
    TEXT = "text"
    CODE = "code"
    UNKNOWN = "unknown"


class ClassificationConfidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class BlockClassification(str, Enum):
    """Content-level verdict for a region of a mixed-content document (PDF).

    ``UNCERTAIN`` regions are never discarded: they are emitted as TEXT
    segments (the conservative default) with ``classification="uncertain"``
    so the decision stays visible and auditable.
    """

    CODE = "code"
    TEXT = "text"
    UNCERTAIN = "uncertain"


@dataclass
class LayoutLine:
    """One visual line of a PDF page with the layout information the
    PDF code/text classifier uses (position, font, monospace-ness).

    ``text`` has words joined by single spaces and no leading indentation;
    indentation is reconstructed later from ``x0`` for code regions only.
    """

    text: str
    page_number: int
    line_index: int  # 0-based order within the page (reading order)
    x0: float
    top: float
    x1: float
    bottom: float
    font_name: Optional[str] = None
    font_size: Optional[float] = None
    is_monospace: bool = False
    char_width: Optional[float] = None  # median glyph advance in points

    @property
    def height(self) -> float:
        return max(0.0, self.bottom - self.top)


@dataclass
class ExtractionBlock:
    """One raw block of extracted content (a PDF page, a DOCX paragraph/table
    row, or the entirety of a plain-text/code/markdown file)."""

    text: str
    block_index: int
    page_number: Optional[int] = None
    # Optional explicit classification, set only by extractors that already
    # know what a block is (currently: Jupyter notebooks, where cell types
    # are authoritative). ``None`` for every other file kind, so existing
    # extraction/segmentation behavior is unchanged.
    kind: Optional[str] = None  # "code" | "text" | None
    language: Optional[str] = None  # tree-sitter language name for code blocks
    # PDF pages only: per-line layout (reading order) and page geometry, so
    # the PDF classifier can reuse this single extraction pass instead of
    # re-opening the file. ``None`` for every other file kind.
    lines: Optional[list[LayoutLine]] = None
    page_width: Optional[float] = None
    page_height: Optional[float] = None


@dataclass
class ExtractionResult:
    """Structured extraction output for a single uploaded file.

    Distinct from ``DocumentParser.parse()`` (which returns a single
    normalized string for the existing text pipeline). This result preserves
    whitespace/newlines and per-block page numbers, which the segmentation
    and code pipelines both depend on.
    """

    document_id: str
    filename: str
    detected_file_type: str  # "pdf" | "docx" | "txt" | "markdown" | "code" | "notebook" | "other"
    blocks: list[ExtractionBlock] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # PDF only: the text exactly as ``DocumentParser._parse_pdf`` would have
    # produced it (per-page ``_normalize_text`` joined by blank lines),
    # computed from the SAME pdfplumber pass. Lets the detection loader feed
    # a text-only PDF to the text pipeline without parsing the PDF again,
    # while keeping text-only results bit-for-bit identical.
    normalized_text: Optional[str] = None

    @property
    def full_text(self) -> str:
        return "\n\n".join(b.text for b in self.blocks)


@dataclass
class Segment:
    """A text or code segment extracted from a single uploaded file.

    Every segment carries enough information to map back to the original
    file (document_id + offsets + optional page/line), and all segments of
    one file share the same ``document_id`` — i.e. the same parent student
    submission identity.
    """

    document_id: str
    segment_type: SegmentType
    content: str
    segment_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    language: Optional[str] = None
    block_index: Optional[int] = None
    page_number: Optional[int] = None
    char_start: Optional[int] = None  # offset within the owning block's text
    char_end: Optional[int] = None
    line_start: Optional[int] = None  # 1-based, within the owning block
    line_end: Optional[int] = None
    confidence: ClassificationConfidence = ClassificationConfidence.HIGH
    warnings: list[str] = field(default_factory=list)
    # --- PDF content-classification metadata (None for other file kinds) ---
    # Last page this segment covers (code can continue across pages);
    # ``line_end`` is then relative to ``page_end``.
    page_end: Optional[int] = None
    # Position of this segment in the document's reading order.
    sequence: Optional[int] = None
    # "code" | "text" | "uncertain" (uncertain content is routed as text).
    classification: Optional[str] = None
    # Combined classifier evidence in [0, 1] (higher = more code-like).
    classification_score: Optional[float] = None
    # One bounding box per page touched: {"page", "x0", "top", "x1", "bottom"}.
    bboxes: list[dict] = field(default_factory=list)

    @property
    def eligible_length(self) -> int:
        """Length (characters) used for weighting this segment in aggregation."""
        return len(self.content)

    @property
    def page_span(self) -> Optional[tuple[int, int]]:
        if self.page_number is None:
            return None
        return (self.page_number, self.page_end or self.page_number)

    def to_dict(self) -> dict:
        """Compact, JSON-friendly view (debugging / reporting)."""
        data = {
            "type": self.segment_type.value,
            "content": self.content,
            "page": self.page_number,
            "confidence": self.confidence.value,
        }
        if self.page_end is not None and self.page_end != self.page_number:
            data["page_end"] = self.page_end
        if self.language:
            data["language"] = self.language
        if self.classification:
            data["classification"] = self.classification
        if self.classification_score is not None:
            data["score"] = round(self.classification_score, 3)
        if self.sequence is not None:
            data["sequence"] = self.sequence
        if self.line_start is not None:
            data["line_start"] = self.line_start
            data["line_end"] = self.line_end
        if self.bboxes:
            data["bboxes"] = self.bboxes
        return data


@dataclass
class SegmentedDocument:
    """All segments produced from one uploaded file, plus bookkeeping."""

    document_id: str
    filename: str
    detected_file_type: str
    segments: list[Segment] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def text_segments(self) -> list[Segment]:
        return [s for s in self.segments if s.segment_type == SegmentType.TEXT]

    def code_segments(self) -> list[Segment]:
        return [s for s in self.segments if s.segment_type == SegmentType.CODE]

    @property
    def has_text(self) -> bool:
        return any(s.content.strip() for s in self.text_segments())

    @property
    def has_code(self) -> bool:
        return any(s.content.strip() for s in self.code_segments())


__all__ = [
    "SegmentType",
    "ClassificationConfidence",
    "BlockClassification",
    "LayoutLine",
    "ExtractionBlock",
    "ExtractionResult",
    "Segment",
    "SegmentedDocument",
]
