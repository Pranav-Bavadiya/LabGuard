"""Tiny dependency-free PDF writer for tests.

Produces real, text-based PDFs (base-14 Type1 fonts, WinAnsi encoding) so
the actual pdfplumber extraction + layout classification path is exercised
without adding reportlab or any other dependency to the project.

Page content is a list of items:
* ``"some text"``                 -> one line in the body font (Helvetica)
* ``("text", "mono")``            -> one line in Courier
* ``("text", "mono", indent)``    -> Courier, indented by ``indent`` spaces
* ``("text", "body", indent_pts)`` -> Helvetica, indented by points
* ``None``                        -> paragraph gap (blank line)
"""

from __future__ import annotations

FONTS = {"body": ("F1", "Helvetica"), "mono": ("F2", "Courier"), "bold": ("F3", "Helvetica-Bold")}
FONT_SIZE = 10
LEADING = 12.5
LEFT = 72
TOP = 760
COURIER_ADVANCE = 0.6 * FONT_SIZE  # 6pt per character


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _page_stream(items: list, page_label: str | None) -> bytes:
    ops: list[str] = []
    y = TOP
    for item in items:
        if item is None:
            y -= LEADING
            continue
        if isinstance(item, str):
            text, kind, indent = item, "body", 0
        else:
            text, kind = item[0], item[1]
            indent = item[2] if len(item) > 2 else 0
        x = LEFT + (indent * COURIER_ADVANCE if kind == "mono" else indent)
        font = FONTS[kind][0]
        ops.append(f"BT /{font} {FONT_SIZE} Tf {x:.2f} {y:.2f} Td ({_escape(text)}) Tj ET")
        y -= LEADING
    if page_label:
        ops.append(f"BT /F1 9 Tf 290 30 Td ({_escape(page_label)}) Tj ET")
    return "\n".join(ops).encode("latin-1")


def make_pdf(pages: list[list], page_numbers: bool = False) -> bytes:
    objects: list[bytes] = []

    def add(obj: bytes) -> int:
        objects.append(obj)
        return len(objects)

    catalog = add(b"")  # placeholder, filled below
    pages_obj = add(b"")
    font_ids = {}
    for key, (name, base) in FONTS.items():
        font_ids[name] = add(
            f"<< /Type /Font /Subtype /Type1 /BaseFont /{base} /Encoding /WinAnsiEncoding >>".encode()
        )
    resources = "<< /Font << " + " ".join(f"/{n} {i} 0 R" for n, i in font_ids.items()) + " >> >>"

    page_ids = []
    for number, items in enumerate(pages, 1):
        stream = _page_stream(items, f"Page {number} of {len(pages)}" if page_numbers else None)
        content_id = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        page_ids.append(add(
            f"<< /Type /Page /Parent {pages_obj} 0 R /MediaBox [0 0 612 792] "
            f"/Resources {resources} /Contents {content_id} 0 R >>".encode()
        ))

    objects[catalog - 1] = f"<< /Type /Catalog /Pages {pages_obj} 0 R >>".encode()
    objects[pages_obj - 1] = (
        f"<< /Type /Pages /Kids [{' '.join(f'{p} 0 R' for p in page_ids)}] /Count {len(page_ids)} >>".encode()
    )

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root {catalog} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def mono_block(source: str) -> list:
    """Code listing in Courier, indentation preserved as character columns."""
    items: list = []
    for raw in source.strip("\n").split("\n"):
        if not raw.strip():
            items.append(None)
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        items.append((raw.strip(), "mono", indent))
    return items


def body_code_block(source: str, indent_pts_per_space: float = 2.8) -> list:
    """Code pasted in the SAME proportional font as the prose (no monospace
    signal at all) -- indentation is still positional."""
    items: list = []
    for raw in source.strip("\n").split("\n"):
        if not raw.strip():
            items.append(None)
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        items.append((raw.strip(), "body", indent * indent_pts_per_space))
    return items


def paragraph(text: str, width: int = 90) -> list:
    """Word-wrap prose into body-font lines, followed by a paragraph gap."""
    words, lines, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        lines.append(cur)
    return lines + [None]
