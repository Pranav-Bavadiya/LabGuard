"""Content-level code/text classification for PDF submissions.

A PDF can hold prose only, code only, or any interleaving of the two
across pages and languages. This module turns the per-line layout captured
by ``structured_extractor`` (ONE pdfplumber pass, reused here) into ordered
TEXT / CODE segments so each portion reaches its existing pipeline.

Pipeline (cheapest evidence first; parsers run only on candidate blocks):

1. Layout normalisation -- per-page paragraph breaks (vertical gaps),
   indentation relative to the page's text margin, running headers/footers
   and page numbers ("furniture", transparent to code continuity), literal
   Markdown fences if a PDF happens to contain them, and whether monospace
   fonts are *informative* for this document (not when every line is mono).
2. Line scoring -- ``code_detection.line_code_score`` (structure vs prose)
   plus small layout bonuses (monospace font, indentation).
3. Region growing with hysteresis -- only STRONG code lines seed a region;
   code-compatible lines (comments, braces, short statements) extend it;
   a short run of prose-looking lines is absorbed only when it is clearly
   *inside* code (same monospace font, or indented under the code with no
   paragraph break -- docstrings, comments, long string literals). A font
   switch or a prose paragraph ends the region. Regions continue across
   page breaks and skip headers/footers, so multi-page listings stay whole.
4. Region verdict -- combined evidence in [0, 1]:
   structure (0.50) + tree-sitter parse quality (0.35) + layout (0.15),
   renormalised over the signals available. >= 0.55 CODE, >= 0.35
   UNCERTAIN (routed as TEXT, flagged), else TEXT. Parse errors lower the
   parser term but cannot veto code with strong structure (incomplete
   student snippets), and tiny regions can never exceed UNCERTAIN.
5. Emission in reading order with page numbers, line numbers, bounding
   boxes, language and confidence. Code indentation is reconstructed from
   x-positions (exact for monospace fonts) so Python stays parseable.
"""

from __future__ import annotations

import logging
import math
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from statistics import median
from typing import Optional

from ..code.languages import detect_language_from_fence_info
from .code_detection import (
    COMPATIBLE_LINE_SCORE,
    PROSE_LINE_SCORE,
    STRONG_LINE_SCORE,
    LineEvidence,
    line_code_score,
    validate_code_block,
)
from .models import (
    BlockClassification,
    ClassificationConfidence,
    ExtractionResult,
    LayoutLine,
    Segment,
    SegmentType,
)

logger = logging.getLogger(__name__)

# --- tunables -------------------------------------------------------------
CODE_THRESHOLD = 0.55
UNCERTAIN_THRESHOLD = 0.35
HIGH_CONFIDENCE_THRESHOLD = 0.75
MONO_LINE_BONUS = 1.0
INDENT_LINE_BONUS = 0.25
MAX_INTERIOR_GAP_LINES = 4
MAX_UNINDENTED_GAP_LINES = 3
MIN_CODE_LINES = 2
MIN_CODE_CHARS = 40
FURNITURE_BAND = 0.08  # top/bottom fraction of the page height
MAX_MONO_FRACTION_FOR_SIGNAL = 0.9

_W_STRUCTURE, _W_PARSER, _W_LAYOUT = 0.50, 0.35, 0.15

_FENCE_RE = re.compile(r"^(`{3,}|~{3,})\s*([^`~]*)$")
_PAGE_NUMBER_RE = re.compile(r"^[-–—\s\[(]*(page\s*)?#(\s*(of|/)\s*#)?[-–—\s\])]*$")
_LISTING_NUMBER_RE = re.compile(r"^(\d{1,4})\s+(\S.*)$")


@dataclass
class _Line:
    layout: LayoutLine
    idx: int
    text: str  # layout text, minus listing line numbers if detected
    evidence: LineEvidence = field(default_factory=lambda: LineEvidence(0.0, 0.0, False, 0.0))
    score: float = 0.0
    mono: bool = False  # monospace AND monospace is informative in this document
    para_break: bool = False  # paragraph gap before this line (same page)
    furniture: bool = False  # running header/footer/page number
    drop: bool = False  # literal fence marker line: not content
    indent: float = 0.0  # points right of the page's text margin
    interior: bool = False  # prose-looking line absorbed INSIDE code (docstring/comment body)

    @property
    def is_seed(self) -> bool:
        return self.score >= STRONG_LINE_SCORE

    @property
    def is_compatible(self) -> bool:
        return self.score >= COMPATIBLE_LINE_SCORE or self.evidence.comment_like


@dataclass
class _Region:
    lines: list[_Line]
    fenced: bool = False
    fence_language: Optional[str] = None
    verdict: BlockClassification = BlockClassification.TEXT
    language: Optional[str] = None
    score: float = 0.0
    confidence: ClassificationConfidence = ClassificationConfidence.LOW
    content: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def first(self) -> int:
        return self.lines[0].idx

    @property
    def last(self) -> int:
        return self.lines[-1].idx


# ---------------------------------------------------------------------------
# 1. collect + normalise layout
# ---------------------------------------------------------------------------

def _synthetic_lines(text: str, page_number: int) -> list[LayoutLine]:
    """Fallback for blocks without layout (never for real PDF extraction):
    one LayoutLine per text line, indentation from leading spaces."""
    out: list[LayoutLine] = []
    y = 0.0
    for raw in text.split("\n"):
        if not raw.strip():
            y += 12.0
            continue
        lead = len(raw) - len(raw.lstrip(" "))
        out.append(LayoutLine(
            text=raw.strip(), page_number=page_number, line_index=len(out),
            x0=72.0 + 6.0 * lead, top=y, x1=72.0 + 6.0 * len(raw), bottom=y + 10.0,
            font_size=10.0, char_width=6.0,
        ))
        y += 12.0
    return out


def _collect_lines(extraction: ExtractionResult) -> tuple[list[_Line], dict[int, float]]:
    lines: list[_Line] = []
    heights: dict[int, float] = {}
    for block in sorted(extraction.blocks, key=lambda b: (b.page_number or 0, b.block_index)):
        page = block.page_number or (block.block_index + 1)
        if block.page_height:
            heights[page] = block.page_height
        layout_lines = block.lines if block.lines is not None else _synthetic_lines(block.text, page)
        for ll in layout_lines:
            if ll.text.strip():
                lines.append(_Line(layout=ll, idx=len(lines), text=ll.text))
    return lines, heights


def _strip_listing_numbers(lines: list[_Line]) -> None:
    """Remove editor/LaTeX listing line numbers ("12  int x = 0;") when 3+
    consecutive lines carry consecutive numbers; otherwise every code line
    would start with a number and no structural pattern could match."""
    i = 0
    while i < len(lines):
        run = []
        expected = None
        j = i
        while j < len(lines):
            m = _LISTING_NUMBER_RE.match(lines[j].text)
            if not m or (expected is not None and int(m.group(1)) != expected):
                break
            run.append((j, m.group(2)))
            expected = int(m.group(1)) + 1
            j += 1
        if len(run) >= 3:
            for k, rest in run:
                lines[k].text = rest
            i = j
        else:
            i += 1


def _mark_furniture(lines: list[_Line], heights: dict[int, float]) -> None:
    pages = {l.layout.page_number for l in lines}
    key_pages: dict[str, set[int]] = defaultdict(set)
    candidates: list[tuple[_Line, str]] = []
    for line in lines:
        h = heights.get(line.layout.page_number)
        if not h or len(line.text.split()) > 12:
            continue
        if not (line.layout.top < FURNITURE_BAND * h or line.layout.bottom > (1 - FURNITURE_BAND) * h):
            continue
        key = re.sub(r"\d+", "#", line.text.lower()).strip()
        if _PAGE_NUMBER_RE.match(key):
            line.furniture = True
        elif re.search(r"[a-z]", key):
            key_pages[key].add(line.layout.page_number)
            candidates.append((line, key))
    if len(pages) >= 2:
        needed = max(2, math.ceil(0.5 * len(pages)))
        for line, key in candidates:
            if len(key_pages[key]) >= needed:
                line.furniture = True


def _mark_page_geometry(lines: list[_Line]) -> None:
    """Paragraph breaks from vertical gaps and indentation from the margin."""
    by_page: dict[int, list[_Line]] = defaultdict(list)
    for line in lines:
        if not line.furniture:
            by_page[line.layout.page_number].append(line)
    for page_lines in by_page.values():
        hs = [l.layout.height for l in page_lines if l.layout.height > 0]
        med_h = median(hs) if hs else 10.0
        gaps = [b.layout.top - a.layout.bottom for a, b in zip(page_lines, page_lines[1:])]
        positive = [g for g in gaps if g >= 0]
        med_gap = median(positive) if positive else 0.2 * med_h
        threshold = med_gap + max(0.45 * med_h, 2.5)
        for (a, b), gap in zip(zip(page_lines, page_lines[1:]), gaps):
            b.para_break = gap > threshold
        margin = min(l.layout.x0 for l in page_lines)
        for l in page_lines:
            l.indent = l.layout.x0 - margin


def _mark_fences(lines: list[_Line]) -> list[_Region]:
    """Literal ```fences``` inside a PDF (e.g. a Markdown file printed to
    PDF): one signal among many -- the enclosed lines become a code region
    and the marker lines are dropped from both outputs."""
    regions: list[_Region] = []
    body = [l for l in lines if not l.furniture]
    i = 0
    while i < len(body):
        m = _FENCE_RE.match(body[i].text)
        if not m:
            i += 1
            continue
        char, width, info = m.group(1)[0], len(m.group(1)), m.group(2).strip()
        close = None
        for j in range(i + 1, len(body)):
            cm = _FENCE_RE.match(body[j].text)
            if cm and cm.group(1)[0] == char and len(cm.group(1)) >= width and not cm.group(2).strip():
                close = j
                break
        if close is None:
            i += 1
            continue
        body[i].drop = body[close].drop = True
        inner = body[i + 1:close]
        if inner:
            regions.append(_Region(lines=inner, fenced=True, fence_language=detect_language_from_fence_info(info)))
        i = close + 1
    return regions


def _score_lines(lines: list[_Line], mono_informative: bool) -> None:
    for line in lines:
        if line.drop:
            continue
        line.evidence = line_code_score(line.text)
        score = line.evidence.score
        line.mono = mono_informative and line.layout.is_monospace
        if line.mono:
            score += MONO_LINE_BONUS
        unit = line.layout.char_width or 5.0
        if not line.furniture and line.indent > max(6.0, 2 * unit):
            score += INDENT_LINE_BONUS
        line.score = score


def _monospace_is_informative(lines: list[_Line]) -> bool:
    body = [l for l in lines if not l.furniture and not l.drop]
    if not body:
        return False
    frac = sum(1 for l in body if l.layout.is_monospace) / len(body)
    return 0.0 < frac <= MAX_MONO_FRACTION_FOR_SIGNAL


# ---------------------------------------------------------------------------
# 3. region growing
# ---------------------------------------------------------------------------

def _grow_regions(lines: list[_Line], assigned: list[Optional[int]], mono_informative: bool) -> list[_Region]:
    n = len(lines)
    regions: list[_Region] = []

    def blocked(k: int) -> bool:
        return lines[k].drop or assigned[k] is not None

    def can_extend(line: _Line, region_mono: bool, para_break: bool) -> bool:
        if mono_informative and line.mono != region_mono:
            return False  # font switch = layout boundary
        if line.is_seed:
            return True
        if para_break:
            # Across a paragraph gap only strong code (or a comment that
            # introduces the next chunk of code) keeps the region going.
            return line.evidence.comment_like
        if line.is_compatible:
            return True
        # Inside a monospace listing, a plain non-prose line ("Sorted", "x")
        # continues the listing.
        return mono_informative and region_mono and line.mono and line.score > PROSE_LINE_SCORE

    def interior_gap_end(start: int, members: list[int], region_mono: bool) -> Optional[int]:
        """If lines[start:k] are a short prose-looking run that sits INSIDE
        the code (closed by a code line at k), return k."""
        gap: list[_Line] = []
        k = start
        while k < n and len(gap) <= MAX_INTERIOR_GAP_LINES:
            line = lines[k]
            if line.furniture:
                k += 1
                continue
            if blocked(k) or (mono_informative and line.mono != region_mono):
                return None
            if gap and (line.is_seed or line.is_compatible):
                if not (mono_informative and region_mono):
                    base = min(lines[m].layout.x0 for m in members)
                    if len(gap) > MAX_UNINDENTED_GAP_LINES:
                        return None
                    if any(g.layout.x0 <= base + 2.0 for g in gap):
                        return None  # back at the code's left edge: prose, not a docstring
                    if gap[0].para_break or line.para_break:
                        return None
                return k
            gap.append(line)
            k += 1
        return None

    for i in range(n):
        seed = lines[i]
        if seed.furniture or blocked(i) or not seed.is_seed:
            continue
        region_mono = seed.mono
        members = [i]

        nxt = i  # backward: absorb code-compatible lines just above the seed
        k = i - 1
        while k >= 0:
            line = lines[k]
            if line.furniture:
                k -= 1
                continue
            if blocked(k) or not can_extend(line, region_mono, lines[nxt].para_break):
                break
            members.append(k)
            nxt = k
            k -= 1

        j = i + 1  # forward
        while j < n:
            line = lines[j]
            if line.furniture:
                j += 1
                continue
            if blocked(j):
                break
            if can_extend(line, region_mono, line.para_break):
                members.append(j)
                j += 1
                continue
            end = interior_gap_end(j, members, region_mono)
            if end is None:
                break
            for m in range(j, end + 1):
                if not lines[m].furniture:
                    members.append(m)
                    lines[m].interior = m < end  # the closing line is real code
            j = end + 1

        members.sort()
        rid = len(regions)
        for m in members:
            assigned[m] = rid
        regions.append(_Region(lines=[lines[m] for m in members]))
    return regions


# ---------------------------------------------------------------------------
# 4. region verdict
# ---------------------------------------------------------------------------

def _reconstruct_code(lines: list[_Line]) -> str:
    """Rebuild indentation from x-positions: exact character columns for
    monospace text, otherwise ranked indentation levels (4 spaces each),
    which preserves Python block structure for proportional fonts too."""
    base = min(l.layout.x0 for l in lines)
    mono = [l for l in lines if l.layout.is_monospace and l.layout.char_width]
    if mono and len(mono) >= 0.6 * len(lines):
        unit = median(l.layout.char_width for l in mono) or 1.0
        indents = [max(0, int(round((l.layout.x0 - base) / unit))) for l in lines]
    else:
        sizes = [l.layout.font_size for l in lines if l.layout.font_size]
        tol = max(2.0, 0.2 * (median(sizes) if sizes else 10.0))
        levels: list[float] = []
        for x in sorted(l.layout.x0 for l in lines):
            if not levels or x - levels[-1] > tol:
                levels.append(x)
        indents = [4 * max(0, bisect_right(levels, l.layout.x0 + 1e-6) - 1) for l in lines]

    out: list[str] = []
    for pos, (line, indent) in enumerate(zip(lines, indents)):
        if pos and line.para_break:
            out.append("")
        out.append(" " * indent + line.text)
    return "\n".join(out)


def _plain_text(lines: list[_Line]) -> str:
    parts: list[str] = []
    for pos, line in enumerate(lines):
        if pos:
            parts.append("\n\n" if line.para_break else "\n")
        parts.append(line.text)
    return "".join(parts)


def _classify_region(region: _Region, mono_informative: bool) -> None:
    lines = region.lines
    region.content = _reconstruct_code(lines)

    if region.fenced:
        validation = validate_code_block(region.content, region.fence_language)
        region.verdict = BlockClassification.CODE
        region.language = region.fence_language or validation.language
        region.score = 1.0 if region.fence_language else 0.8
        region.confidence = (
            ClassificationConfidence.HIGH if region.fence_language else ClassificationConfidence.MEDIUM
        )
        return

    count = len(lines)
    seeds = sum(1 for l in lines if l.is_seed)
    # Docstring/comment bodies were only absorbed because they sit inside
    # code; they count as neutral rather than as evidence against it.
    statement_lines = [l for l in lines if not l.interior and not l.evidence.comment_like]
    seed_frac = seeds / max(1, len(statement_lines))
    struct_mean = sum(
        max(0.0, l.evidence.score) if l.interior else max(-3.0, min(4.0, l.evidence.score))
        for l in lines
    ) / count
    structure = 0.5 * min(1.0, seed_frac / 0.5) + 0.5 * max(0.0, min(1.0, struct_mean / 2.5))

    validation = validate_code_block(region.content)
    parser: Optional[float] = None
    if validation.parsed:
        if validation.structural_signals > 0:
            parser = validation.parser_quality
        elif (validation.error_ratio or 0.0) > 0.05:
            parser = 0.0
        # error-free but structure-free (e.g. SQL, declarations): no vote

    layout: Optional[float] = None
    if mono_informative:
        layout = sum(1 for l in lines if l.layout.is_monospace) / count

    parts = [(structure, _W_STRUCTURE)]
    if parser is not None:
        parts.append((parser, _W_PARSER))
    if layout is not None:
        parts.append((layout, _W_LAYOUT))
    score = sum(v * w for v, w in parts) / sum(w for _, w in parts)

    chars = sum(len(l.text.strip()) for l in lines)
    if count < MIN_CODE_LINES or chars < MIN_CODE_CHARS:
        score = min(score, CODE_THRESHOLD - 0.01)  # too little evidence to call code

    region.score = score
    region.language = validation.language
    if score >= CODE_THRESHOLD:
        region.verdict = BlockClassification.CODE
        region.confidence = (
            ClassificationConfidence.HIGH if score >= HIGH_CONFIDENCE_THRESHOLD else ClassificationConfidence.MEDIUM
        )
        if region.language is None:
            region.warnings.append("code block language could not be determined")
    elif score >= UNCERTAIN_THRESHOLD:
        region.verdict = BlockClassification.UNCERTAIN
        region.confidence = ClassificationConfidence.LOW
        region.warnings.append("block could not be confidently classified as code; routed to text pipeline")
    else:
        region.verdict = BlockClassification.TEXT


def _merge_adjacent_code(regions: list[_Region], lines: list[_Line]) -> list[_Region]:
    """Join CODE regions separated only by headers/footers/fence markers and
    sharing a language (e.g. a listing split by a font quirk at a page
    break), so one program isn't cut into several AST inputs."""
    merged: list[_Region] = []
    for region in regions:
        prev = merged[-1] if merged else None
        if (
            prev is not None
            and not prev.fenced and not region.fenced
            and prev.verdict == region.verdict == BlockClassification.CODE
            and prev.language == region.language
            and all(lines[k].furniture or lines[k].drop for k in range(prev.last + 1, region.first))
        ):
            prev.lines.extend(region.lines)
            prev.content = _reconstruct_code(prev.lines)
            prev.score = max(prev.score, region.score)
            if region.confidence == ClassificationConfidence.HIGH:
                prev.confidence = ClassificationConfidence.HIGH
            continue
        merged.append(region)
    return merged


# ---------------------------------------------------------------------------
# 5. emission
# ---------------------------------------------------------------------------

def _bboxes(lines: list[_Line]) -> list[dict]:
    boxes: dict[int, list[float]] = {}
    for l in lines:
        b = boxes.setdefault(l.layout.page_number, [l.layout.x0, l.layout.top, l.layout.x1, l.layout.bottom])
        b[0], b[1] = min(b[0], l.layout.x0), min(b[1], l.layout.top)
        b[2], b[3] = max(b[2], l.layout.x1), max(b[3], l.layout.bottom)
    return [
        {"page": p, "x0": round(b[0], 1), "top": round(b[1], 1), "x1": round(b[2], 1), "bottom": round(b[3], 1)}
        for p, b in sorted(boxes.items())
    ]


def _segment(lines: list[_Line], segment_type: SegmentType, content: str, **kwargs) -> Segment:
    first, last = lines[0].layout, lines[-1].layout
    return Segment(
        document_id="",
        segment_type=segment_type,
        content=content,
        block_index=first.page_number - 1,
        page_number=first.page_number,
        page_end=last.page_number,
        line_start=first.line_index + 1,
        line_end=last.line_index + 1,
        bboxes=_bboxes(lines),
        **kwargs,
    )


def _emit(lines: list[_Line], regions: list[_Region]) -> list[Segment]:
    owner: dict[int, _Region] = {}
    for region in regions:
        if region.verdict != BlockClassification.TEXT:
            for l in region.lines:
                owner[l.idx] = region

    segments: list[Segment] = []
    text_run: list[_Line] = []

    def flush() -> None:
        if text_run:
            segments.append(_segment(
                text_run, SegmentType.TEXT, _plain_text(text_run),
                confidence=ClassificationConfidence.HIGH, classification=BlockClassification.TEXT.value,
            ))
            text_run.clear()

    emitted: set[int] = set()
    for line in lines:
        if line.drop:
            continue
        region = owner.get(line.idx)
        if region is None:
            if text_run and text_run[-1].layout.page_number != line.layout.page_number:
                flush()  # text segments never span pages
            text_run.append(line)
            continue
        if id(region) in emitted:
            continue
        flush()
        emitted.add(id(region))
        if region.verdict == BlockClassification.CODE:
            segments.append(_segment(
                region.lines, SegmentType.CODE, region.content,
                language=region.language, confidence=region.confidence,
                classification=BlockClassification.CODE.value,
                classification_score=region.score, warnings=list(region.warnings),
            ))
        else:  # UNCERTAIN -> text pipeline, original content preserved, flagged
            segments.append(_segment(
                region.lines, SegmentType.TEXT, _plain_text(region.lines),
                confidence=ClassificationConfidence.LOW,
                classification=BlockClassification.UNCERTAIN.value,
                classification_score=region.score, warnings=list(region.warnings),
            ))
    flush()

    for seq, seg in enumerate(segments):
        seg.sequence = seq
    return segments


def segment_pdf(extraction: ExtractionResult) -> tuple[list[Segment], list[str]]:
    """Classify an extracted PDF into ordered TEXT/CODE segments.

    Returns ``(segments, warnings)``; ``segments`` carry an empty
    ``document_id`` that the caller (``segment_document``) fills in.
    """
    warnings: list[str] = []
    lines, heights = _collect_lines(extraction)
    if not lines:
        return [], warnings

    _strip_listing_numbers(lines)
    _mark_furniture(lines, heights)
    _mark_page_geometry(lines)
    fenced = _mark_fences(lines)
    mono_informative = _monospace_is_informative(lines)
    _score_lines(lines, mono_informative)

    assigned: list[Optional[int]] = [None] * len(lines)
    for rid, region in enumerate(fenced):
        for l in region.lines:
            assigned[l.idx] = -1 - rid  # pre-claimed: never re-grown
    regions = sorted(fenced + _grow_regions(lines, assigned, mono_informative), key=lambda r: r.first)

    for region in regions:
        _classify_region(region, mono_informative)
    regions = _merge_adjacent_code(regions, lines)
    segments = _emit(lines, regions)

    code = [r for r in regions if r.verdict == BlockClassification.CODE]
    uncertain = sum(1 for r in regions if r.verdict == BlockClassification.UNCERTAIN)
    if uncertain:
        warnings.append(
            f"{extraction.filename}: {uncertain} PDF block(s) could not be confidently classified "
            "as code and were analysed as text"
        )
    if any(r.language is None for r in code):
        warnings.append(f"{extraction.filename}: a PDF code block's language could not be determined")
    logger.debug(
        "PDF classified | file=%r lines=%d regions=%d code=%d (%s) uncertain=%d mono_signal=%s",
        extraction.filename, len(lines), len(regions), len(code),
        sorted({str(r.language) for r in code}), uncertain, mono_informative,
    )
    return segments, warnings


__all__ = ["segment_pdf", "CODE_THRESHOLD", "UNCERTAIN_THRESHOLD"]
