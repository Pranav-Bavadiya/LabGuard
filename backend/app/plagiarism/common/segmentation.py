"""Document segmentation: turn one uploaded file's extracted content into
natural-language text segments and source-code segments.

Routing rules (by file kind, i.e. by extension -- never by guessing the
content of an ordinary file):

* ``code``     (.py, .cpp, .java, ...)  -> the WHOLE file is one CODE segment,
  language taken from the extension. No text classification is run, so the
  file never reaches GST / POS / stylometry.
* ``txt`` / ``markdown`` / ``docx`` / ``other`` -> the WHOLE extracted content
  is TEXT. No language detection, no tree-sitter, and Markdown code fences
  do not change the decision: a .txt or .docx that happens to contain code
  stays in the text pipeline.
* ``notebook`` (.ipynb) -> unchanged: cell types are authoritative (code
  cells -> one CODE segment, markdown cells -> TEXT, raw/outputs ignored).
* ``pdf``      -> content-level classification (``pdf_segmentation``):
  layout + structural + parser evidence separates code regions from prose,
  so each portion reaches its own existing pipeline.

Never splits one uploaded file into multiple student submissions: every
segment produced here keeps the same ``document_id`` as its parent file.
"""

from __future__ import annotations

import logging

from ..code.languages import (
    best_effort_detect_language,
    detect_language_from_extension,
)
from .models import (
    ClassificationConfidence,
    ExtractionBlock,
    ExtractionResult,
    Segment,
    SegmentedDocument,
    SegmentType,
)
from .pdf_segmentation import segment_pdf

logger = logging.getLogger(__name__)

# File kinds (from ``structured_extractor.detect_file_kind``) whose whole
# content goes to the text pipeline.
TEXT_FILE_KINDS = frozenset({"txt", "markdown", "docx", "other"})


def _segment_whole_block_as_code(block: ExtractionBlock, language: str | None, confidence: ClassificationConfidence) -> Segment:
    text = block.text
    return Segment(
        document_id="",
        segment_type=SegmentType.CODE,
        content=text,
        language=language,
        block_index=block.block_index,
        page_number=block.page_number,
        char_start=0,
        char_end=len(text),
        line_start=1,
        line_end=text.count("\n") + 1,
        confidence=confidence,
        warnings=[] if language else ["language could not be determined for this code file"],
    )


def _segment_whole_block_as_text(block: ExtractionBlock) -> Segment | None:
    if not block.text.strip():
        return None
    text = block.text
    return Segment(
        document_id="",
        segment_type=SegmentType.TEXT,
        content=text,
        block_index=block.block_index,
        page_number=block.page_number,
        char_start=0,
        char_end=len(text),
        line_start=1,
        line_end=text.count("\n") + 1,
        confidence=ClassificationConfidence.HIGH,
    )


def segment_document(extraction: ExtractionResult, document_id: str) -> SegmentedDocument:
    """Segment one extracted, uploaded file into text/code segments.

    All produced segments carry ``document_id`` — they are internal
    representations of the same parent submission, never new submissions.
    """
    filename = extraction.filename
    kind = extraction.detected_file_type
    warnings = list(extraction.warnings)
    segments: list[Segment] = []

    if kind == "code":
        # The extension itself names a programming language: the entire file
        # is source code.
        ext_language = detect_language_from_extension(filename)
        for block in extraction.blocks:
            if not block.text.strip():
                continue
            if ext_language is not None:
                segments.append(_segment_whole_block_as_code(block, ext_language, ClassificationConfidence.HIGH))
            else:
                # Defensive only: every CODE_EXTENSIONS entry has a language
                # mapping, so this is reached only if the two lists drift.
                guessed_lang, _ = best_effort_detect_language(block.text)
                confidence = ClassificationConfidence.MEDIUM if guessed_lang else ClassificationConfidence.LOW
                segments.append(_segment_whole_block_as_code(block, guessed_lang, confidence))
                if guessed_lang is None:
                    warnings.append(
                        f"{filename}: recognized as source code by extension but language is unsupported"
                    )

    elif kind == "notebook":
        # Jupyter notebook: cell types are authoritative (the extractor
        # already merged all code cells into one code block and kept each
        # markdown cell as a text block), so no fence/heuristic guessing is
        # needed here. Markdown cells are documentation, so any fenced
        # snippets inside them intentionally stay text.
        for block in extraction.blocks:
            if not block.text.strip():
                continue
            if block.kind == "code":
                confidence = (
                    ClassificationConfidence.HIGH if block.language else ClassificationConfidence.LOW
                )
                segments.append(_segment_whole_block_as_code(block, block.language, confidence))
            else:
                seg = _segment_whole_block_as_text(block)
                if seg:
                    segments.append(seg)

    elif kind == "pdf":
        pdf_segments, pdf_warnings = segment_pdf(extraction)
        segments.extend(pdf_segments)
        warnings.extend(pdf_warnings)

    else:
        # txt / markdown / docx / other: the extension says "document", so
        # everything extracted is natural-language text. Fenced or pasted
        # code inside does NOT change routing.
        if kind not in TEXT_FILE_KINDS:  # pragma: no cover - defensive
            logger.debug("Unknown file kind %r for %s; treating as text", kind, filename)
        for block in extraction.blocks:
            seg = _segment_whole_block_as_text(block)
            if seg:
                segments.append(seg)

    for seg in segments:
        seg.document_id = document_id

    if not segments:
        warnings.append(f"{filename}: no analyzable text or code segments were found")

    return SegmentedDocument(
        document_id=document_id,
        filename=filename,
        detected_file_type=kind,
        segments=segments,
        warnings=warnings,
    )


__all__ = ["segment_document", "TEXT_FILE_KINDS"]
