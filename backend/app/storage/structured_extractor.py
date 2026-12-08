"""Structured, position-preserving extraction for the single-file plagiarism
pipeline.

This is deliberately separate from ``docx_parser.DocumentParser``: that
parser normalizes/collapses whitespace to produce a single plain-text blob
for the *existing* text plagiarism pipeline, which is correct for prose but
would corrupt source code (indentation, blank lines, exact tokens all
matter for AST/token analysis). This module preserves raw block text
(PDF pages, DOCX paragraphs/tables, or the whole file for txt/code/markdown)
along with page numbers, so segmentation and the code pipeline can report
accurate source positions.

Reuses the same optional dependencies (pdfplumber, python-docx, chardet) as
``docx_parser`` and raises the same exception types so callers can handle
both uniformly.
"""

from __future__ import annotations

import io
import json
import logging
import re
import time
from collections import Counter
from pathlib import Path
from statistics import median

import chardet

from .docx_parser import (
    CorruptedFileError,
    DocumentParser,
    EmptyFileError,
    FileParseError,
    UnsupportedFileTypeError,
)

try:
    import pdfplumber

    PDF_AVAILABLE = True
except ImportError:
    PDF_AVAILABLE = False

try:
    from docx import Document as DocxDocument

    DOCX_AVAILABLE = True
except ImportError:
    DOCX_AVAILABLE = False

from ..plagiarism.code.languages import (
    EXTENSION_LANGUAGE_MAP,
    detect_language_from_fence_info,
)
from ..plagiarism.common.models import ExtractionBlock, ExtractionResult, LayoutLine

logger = logging.getLogger(__name__)

# Source-code extensions routed straight to the code pipeline (file-type
# detection only; the tree-sitter language mapping lives in
# plagiarism/code/languages.py). Kept a superset of EXTENSION_LANGUAGE_MAP so
# every extension the code pipeline can parse is also routed to it.
CODE_EXTENSIONS = {
    ".py", ".java", ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".hh",
    ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rb", ".php",
    ".cs", ".rs", ".kt", ".kts", ".swift", ".scala", ".sql", ".sh", ".bash",
    ".m", ".lua", ".r", ".pl", ".hs", ".ml",
} | set(EXTENSION_LANGUAGE_MAP)
MARKDOWN_EXTENSIONS = {".md", ".markdown"}
TEXT_EXTENSIONS = {".txt"}
NOTEBOOK_EXTENSIONS = {".ipynb"}

SCANNED_PDF_MESSAGE = (
    "contains no extractable text. It may be a scanned or image-only PDF; "
    "OCR is not supported, so please submit a text-based PDF"
)

ENCODINGS = ["utf-8", "latin-1", "iso-8859-1", "cp1252", "ascii"]
MIN_CONTENT_LENGTH = 1
MAX_CONTENT_LENGTH = 5_000_000
# Notebooks routinely embed base64 images/plots in their outputs, so the raw
# file is much larger than the source it actually contains. The raw-size cap
# is therefore higher for notebooks; the extracted source is still capped by
# MAX_CONTENT_LENGTH below.
MAX_NOTEBOOK_BYTES = 50_000_000


def detect_file_kind(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in {".docx", ".doc"}:
        return "docx"
    if ext in MARKDOWN_EXTENSIONS:
        return "markdown"
    if ext in NOTEBOOK_EXTENSIONS:
        return "notebook"
    if ext in CODE_EXTENSIONS:
        return "code"
    if ext in TEXT_EXTENSIONS:
        return "txt"
    return "other"


def _decode_bytes(data: bytes, filename: str) -> str:
    if not data:
        raise EmptyFileError("File is empty")

    detected_encoding = None
    try:
        detection = chardet.detect(data)
        if detection and detection.get("encoding"):
            detected_encoding = detection["encoding"]
    except Exception as exc:  # pragma: no cover - chardet is very tolerant
        logger.debug("chardet failed for %s: %s", filename, exc)

    encodings_to_try: list[str] = []
    if detected_encoding and detected_encoding.lower() not in [e.lower() for e in ENCODINGS]:
        encodings_to_try.append(detected_encoding)
    encodings_to_try.extend(ENCODINGS)

    last_error: Exception | None = None
    for encoding in encodings_to_try:
        try:
            text = data.decode(encoding, errors="strict")
            if text.startswith("﻿"):
                text = text[1:]
            return text
        except Exception as exc:  # noqa: BLE001 - try next encoding
            last_error = exc
            continue

    # Last resort: decode with replacement so we never hard-crash extraction.
    logger.warning(
        "Could not decode %s cleanly with any known encoding (%s); using utf-8 replace",
        filename,
        last_error,
    )
    text = data.decode("utf-8", errors="replace")
    if text.startswith("﻿"):
        text = text[1:]
    return text


def extract_structured(
    file_content: bytes, filename: str, document_id: str = ""
) -> ExtractionResult:
    """Extract a single uploaded file into position-preserving blocks.

    Raises the same exception hierarchy as ``docx_parser.DocumentParser``.
    """
    start = time.perf_counter()
    if not file_content:
        logger.warning("extract_structured: empty file | filename=%r document_id=%s", filename, document_id)
        raise EmptyFileError("File is empty")
    kind = detect_file_kind(filename)
    size_limit = MAX_NOTEBOOK_BYTES if kind == "notebook" else MAX_CONTENT_LENGTH * 2
    if len(file_content) > size_limit:
        logger.error(
            "extract_structured: file too large | filename=%r bytes=%d limit=%d",
            filename, len(file_content), size_limit,
        )
        raise FileParseError(
            f"File exceeds maximum size ({len(file_content)} bytes)"
        )

    warnings: list[str] = []
    logger.debug(
        "extract_structured | filename=%r document_id=%s kind=%s bytes=%d",
        filename, document_id, kind, len(file_content),
    )

    normalized_text: str | None = None
    if kind == "pdf":
        blocks, normalized_text = _extract_pdf_blocks(file_content, filename, warnings)
    elif kind == "docx":
        blocks = _extract_docx_blocks(file_content, filename, warnings)
    elif kind == "notebook":
        blocks = _extract_notebook_blocks(file_content, filename, warnings)
    elif kind in {"markdown", "code", "txt", "other"}:
        text = _decode_bytes(file_content, filename)
        blocks = [ExtractionBlock(text=text, block_index=0, page_number=None)]
        if kind == "other":
            warnings.append(
                f"Unrecognized extension for {filename}; treated as plain text"
            )
    else:  # pragma: no cover - defensive
        raise UnsupportedFileTypeError(f"Unsupported file type: {filename}")

    total_len = sum(len(b.text) for b in blocks)
    if total_len < MIN_CONTENT_LENGTH:
        logger.warning(
            "extract_structured: too little text (%d < %d chars) | filename=%r kind=%s",
            total_len, MIN_CONTENT_LENGTH, filename, kind,
        )
        raise EmptyFileError(f"{filename}: no readable content extracted")

    logger.info(
        "Extracted %s | filename=%r document_id=%s blocks=%d chars=%d warnings=%d in %.0f ms",
        kind, filename, document_id, len(blocks), total_len, len(warnings),
        (time.perf_counter() - start) * 1000,
    )
    if warnings:
        logger.debug("Extraction warnings for %r: %s", filename, warnings)
    return ExtractionResult(
        document_id=document_id,
        filename=filename,
        detected_file_type=kind,
        blocks=blocks,
        warnings=warnings,
        normalized_text=normalized_text,
    )


# --- PDF -------------------------------------------------------------------
#
# A PDF is opened ONCE. For every page we keep:
#   * ``page.extract_text()`` -- the exact call the legacy DocumentParser
#     makes, so a text-only PDF's text-pipeline input stays bit-for-bit
#     identical (``ExtractionResult.normalized_text``);
#   * per-line layout (x/y position, dominant font, size, monospace flag)
#     from ``page.extract_text_lines()`` -- the signals the PDF code/text
#     classifier needs (indentation, monospaced fonts, vertical gaps).
# pdfplumber (already a dependency) exposes per-character font names and
# positions, which is all the layout information the classifier uses, so no
# second PDF library is required.

_MONO_FONT_NAME_RE = re.compile(
    r"mono|courier|consol|menlo|monaco|inconsolata|code|cmtt|lmtt|typewriter|"
    r"fixed|terminal|lucidaconsole",
    re.IGNORECASE,
)
_MIN_CHARS_FOR_WIDTH_TEST = 6


def _font_is_monospace(font_name: str | None) -> bool:
    if not font_name:
        return False
    base = font_name.split("+", 1)[-1]  # drop subset prefix ("ABCDEF+Consolas")
    return bool(_MONO_FONT_NAME_RE.search(base))


def _layout_line(line: dict, page_number: int, line_index: int) -> LayoutLine | None:
    """Build a LayoutLine from one ``extract_text_lines`` entry."""
    text = (line.get("text") or "").strip()
    chars = [c for c in (line.get("chars") or []) if (c.get("text") or "").strip()]
    if not text or not chars:
        return None

    widths = [max(0.0, float(c["x1"]) - float(c["x0"])) for c in chars]
    sizes = [float(c.get("size") or 0.0) for c in chars]
    font_size = median(sizes) if sizes else None
    font_name = Counter(c.get("fontname") for c in chars).most_common(1)[0][0]

    name_hits = sum(1 for c in chars if _font_is_monospace(c.get("fontname")))
    monospace = name_hits / len(chars) >= 0.6
    if not monospace and len(chars) >= _MIN_CHARS_FOR_WIDTH_TEST and font_size:
        # Font names are not always informative (embedded subsets, custom
        # names); equal advance widths across varied glyphs are.
        letters = {c["text"] for c in chars if c["text"].isalpha()}
        if len(letters) >= 3 and (max(widths) - min(widths)) <= 0.03 * font_size:
            monospace = True

    return LayoutLine(
        text=text,
        page_number=page_number,
        line_index=line_index,
        x0=min(float(c["x0"]) for c in chars),
        top=float(line.get("top", chars[0].get("top", 0.0))),
        x1=max(float(c["x1"]) for c in chars),
        bottom=float(line.get("bottom", chars[0].get("bottom", 0.0))),
        font_name=font_name,
        font_size=font_size,
        is_monospace=monospace,
        char_width=median(widths) if widths else None,
    )


def _extract_pdf_blocks(
    file_content: bytes, filename: str, warnings: list[str]
) -> tuple[list[ExtractionBlock], str]:
    """Return (one block per page with layout lines, legacy-normalized text)."""
    if not PDF_AVAILABLE:
        raise UnsupportedFileTypeError(
            "PDF parsing not available. Install pdfplumber: pip install pdfplumber"
        )

    blocks: list[ExtractionBlock] = []
    legacy_parts: list[str] = []
    try:
        with pdfplumber.open(io.BytesIO(file_content)) as pdf:
            if not pdf.pages:
                raise EmptyFileError("PDF contains no pages")
            for page_num, page in enumerate(pdf.pages, 1):
                layout_lines: list[LayoutLine] = []
                try:
                    raw_text = page.extract_text()
                    for line in page.extract_text_lines(strip=True, return_chars=True):
                        built = _layout_line(line, page_num, len(layout_lines))
                        if built is not None:
                            layout_lines.append(built)
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"page {page_num}: extraction failed ({exc})")
                    raw_text = None
                if raw_text:
                    normalized = DocumentParser._normalize_text(raw_text)
                    if normalized:
                        legacy_parts.append(normalized)
                blocks.append(
                    ExtractionBlock(
                        text=raw_text or "",
                        block_index=page_num - 1,
                        page_number=page_num,
                        lines=layout_lines,
                        page_width=float(page.width),
                        page_height=float(page.height),
                    )
                )
                close = getattr(page, "close", None)  # free per-page caches
                if callable(close):
                    close()
    except EmptyFileError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CorruptedFileError(f"Invalid or corrupted PDF file: {exc}") from exc

    if not any(b.text.strip() for b in blocks):
        raise EmptyFileError(f"PDF {filename} {SCANNED_PDF_MESSAGE}")
    return blocks, "\n\n".join(legacy_parts)


def validate_pdf_text_layer(file_content: bytes, filename: str) -> None:
    """Cheap upload-time check that a PDF opens and has a text layer.

    Stops at the first page with any visible character, so it never does a
    full extraction. Raises CorruptedFileError / EmptyFileError.
    """
    if not PDF_AVAILABLE:
        return  # cannot check; detection will report it later
    if not file_content:
        raise EmptyFileError("File is empty")
    try:
        with pdfplumber.open(io.BytesIO(file_content)) as pdf:
            if not pdf.pages:
                raise EmptyFileError(f"PDF {filename} contains no pages")
            for page in pdf.pages:
                if any((c.get("text") or "").strip() for c in page.chars):
                    return
    except EmptyFileError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CorruptedFileError(f"Invalid or corrupted PDF file: {exc}") from exc
    raise EmptyFileError(f"PDF {filename} {SCANNED_PDF_MESSAGE}")


def _extract_docx_blocks(
    file_content: bytes, filename: str, warnings: list[str]
) -> list[ExtractionBlock]:
    if not DOCX_AVAILABLE:
        raise UnsupportedFileTypeError(
            "DOCX parsing not available. Install python-docx: pip install python-docx"
        )

    try:
        doc = DocxDocument(io.BytesIO(file_content))
    except Exception as exc:  # noqa: BLE001
        raise CorruptedFileError(f"Invalid or corrupted DOCX file: {exc}") from exc

    blocks: list[ExtractionBlock] = []
    idx = 0
    for para in doc.paragraphs:
        if para.text.strip():
            blocks.append(ExtractionBlock(text=para.text, block_index=idx, page_number=None))
            idx += 1

    for table in doc.tables:
        for row in table.rows:
            row_text = " | ".join(cell.text.strip() for cell in row.cells)
            if row_text.strip():
                blocks.append(ExtractionBlock(text=row_text, block_index=idx, page_number=None))
                idx += 1

    if not blocks:
        raise EmptyFileError(f"DOCX {filename} contains no readable text")
    return blocks


# --- Jupyter notebook (.ipynb) support -----------------------------------
#
# A notebook is JSON, not prose or source. Feeding the raw JSON to the text
# pipeline would compare metadata, execution counts, outputs and base64
# images instead of what the student wrote, and the code pipeline would
# never see the code. So the notebook is parsed here and flattened into:
#
#   * one TEXT block per non-empty markdown cell, and
#   * ONE CODE block holding every code cell joined in notebook order.
#
# All code cells are merged into a single block on purpose: a notebook is
# one program split across cells (a function defined in cell 2 is used in
# cell 7), so the AST/token pipeline must see it as a whole, exactly like a
# ``.py`` file. Outputs, cell metadata and raw cells are intentionally
# dropped: they are not authored content.

# Cell magics whose body is still ordinary Python (only the magic line is
# dropped). Any other cell magic (%%bash, %%html, %%writefile, %%sql, ...)
# means the cell body is not Python, so the whole cell is skipped.
_PYTHON_CELL_MAGICS = {
    "time", "timeit", "capture", "prun", "lprun", "debug", "python", "python3", "py",
}
_LINE_MAGIC_RE = re.compile(r"^\s*%[A-Za-z_]")
_SHELL_ESCAPE_RE = re.compile(r"^\s*![^=]")


def _cell_source(cell: dict) -> str:
    """Return a cell's source text. nbformat stores it as a string or a list
    of lines (v4 ``source``; v3 ``input``)."""
    src = cell.get("source")
    if src is None:
        src = cell.get("input", "")
    if isinstance(src, list):
        src = "".join(str(part) for part in src)
    return src if isinstance(src, str) else ""


def _clean_python_cell(source: str) -> str | None:
    """Strip IPython-only syntax (magics / shell escapes) that is not valid
    Python. Returns ``None`` when the whole cell is not Python code."""
    lines = source.replace("\r\n", "\n").replace("\r", "\n").split("\n")

    if lines and lines[0].lstrip().startswith("%%"):
        parts = lines[0].lstrip()[2:].split()
        magic = parts[0].lower() if parts else ""
        if magic not in _PYTHON_CELL_MAGICS:
            return None
        lines = lines[1:]

    cleaned = [
        "" if (_LINE_MAGIC_RE.match(line) or _SHELL_ESCAPE_RE.match(line)) else line
        for line in lines
    ]
    return "\n".join(cleaned)


def _notebook_language(nb: dict, warnings: list[str], filename: str) -> str | None:
    """Resolve the notebook's code language to a tree-sitter language name.

    Defaults to Python when the notebook declares nothing (the overwhelmingly
    common case). A declared-but-unsupported language (R, Julia, ...) yields
    ``None`` so the code pipeline reports it as unsupported rather than
    silently parsing it with the wrong grammar.
    """
    metadata = nb.get("metadata") if isinstance(nb.get("metadata"), dict) else {}
    language_info = metadata.get("language_info") if isinstance(metadata.get("language_info"), dict) else {}
    kernelspec = metadata.get("kernelspec") if isinstance(metadata.get("kernelspec"), dict) else {}

    declared = (
        language_info.get("name") or kernelspec.get("language") or kernelspec.get("name") or ""
    )
    declared = str(declared).strip()
    if not declared:
        return "python"

    language = detect_language_from_fence_info(declared)
    if language is None:
        warnings.append(
            f"{filename}: notebook language {declared!r} is not supported by the code pipeline"
        )
    return language


def _notebook_cells(nb: dict) -> list[dict]:
    """Flatten nbformat v4 (``cells``) and v3 (``worksheets[].cells``)."""
    cells = nb.get("cells")
    if isinstance(cells, list):
        return [c for c in cells if isinstance(c, dict)]

    flattened: list[dict] = []
    worksheets = nb.get("worksheets")
    if isinstance(worksheets, list):
        for ws in worksheets:
            if isinstance(ws, dict) and isinstance(ws.get("cells"), list):
                flattened.extend(c for c in ws["cells"] if isinstance(c, dict))
    return flattened


def _decode_notebook(file_content: bytes, filename: str) -> str:
    # Notebooks are UTF-8 by spec; try that strictly first (handling a BOM)
    # before falling back to the general encoding sniffing.
    try:
        return file_content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _decode_bytes(file_content, filename)


def _extract_notebook_blocks(
    file_content: bytes, filename: str, warnings: list[str]
) -> list[ExtractionBlock]:
    try:
        nb = json.loads(_decode_notebook(file_content, filename))
    except (ValueError, RecursionError) as exc:  # JSONDecodeError is a ValueError
        raise CorruptedFileError(f"Invalid notebook (not valid JSON): {exc}") from exc

    if not isinstance(nb, dict):
        raise CorruptedFileError("Invalid notebook: top-level JSON value is not an object")

    cells = _notebook_cells(nb)
    if not cells:
        raise EmptyFileError(f"Notebook {filename} contains no cells")

    language = _notebook_language(nb, warnings, filename)
    is_python = language == "python"

    blocks: list[ExtractionBlock] = []
    code_chunks: list[str] = []
    skipped_cells = 0

    for cell in cells:
        cell_type = cell.get("cell_type")
        source = _cell_source(cell)
        if not source.strip():
            continue

        if cell_type in {"markdown", "heading"}:
            blocks.append(
                ExtractionBlock(text=source, block_index=len(blocks), page_number=None, kind="text")
            )
        elif cell_type == "code":
            if is_python:
                cleaned = _clean_python_cell(source)
                if cleaned is None:
                    skipped_cells += 1
                    continue
                source = cleaned
            if source.strip():
                code_chunks.append(source.rstrip("\n"))
        # raw cells (and unknown cell types) are not authored content: ignored

    if skipped_cells:
        warnings.append(
            f"{filename}: skipped {skipped_cells} non-Python cell-magic cell(s) (e.g. %%bash, %%html)"
        )

    if code_chunks:
        blocks.append(
            ExtractionBlock(
                text="\n\n".join(code_chunks),
                block_index=len(blocks),
                page_number=None,
                kind="code",
                language=language,
            )
        )

    if not blocks:
        raise EmptyFileError(f"Notebook {filename} contains no readable code or text cells")
    return blocks


__all__ = [
    "extract_structured",
    "detect_file_kind",
    "validate_pdf_text_layer",
    "CODE_EXTENSIONS",
    "MARKDOWN_EXTENSIONS",
    "NOTEBOOK_EXTENSIONS",
    "TEXT_EXTENSIONS",
]
