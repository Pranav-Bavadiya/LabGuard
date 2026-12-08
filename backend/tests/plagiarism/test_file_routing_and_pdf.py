"""Extension-based routing for ordinary files + PDF code/text classification.

Covers:
* source files -> code pipeline only; txt/md/docx -> text pipeline only
  (Markdown fences / pasted code never change routing);
* PDF: text-only, code-only (with and without a monospace font), mixed with
  two languages on two pages, code spanning a page break, prose full of
  code keywords, program output, literal fences, scanned (no text layer);
* the detection loader: single extraction / single GridFS read, PDF text
  bit-identical to the legacy parser, code never reaches the text pipeline;
* end-to-end detection, ZIP and upload-time handling for PDFs.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile

import pytest

from app.plagiarism.common.models import ExtractionBlock, ExtractionResult, SegmentType
from app.plagiarism.common.segmentation import segment_document
from app.plagiarism.code.languages import parse_source
from app.plagiarism.orchestration.pipeline import unify_results
from app.services.detection_orchestration_service import DetectionOrchestrationService
from app.services.detection_service import PlagiarismConfig, PlagiarismDetector
from app.storage.docx_parser import DocumentParser, EmptyFileError
from app.storage.structured_extractor import (
    detect_file_kind,
    extract_structured,
    validate_pdf_text_layer,
)
from app.zipsubmission.zip_orchestration import ZipSubmissionInput, run_zip_aware_detection
from pdf_helpers import body_code_block, make_pdf, mono_block, paragraph

# ---------------------------------------------------------------------------
# fixtures / sample content
# ---------------------------------------------------------------------------

CPP_BUBBLE = """
void bubbleSort(int arr[], int n) {
    for (int i = 0; i < n - 1; i++) {
        for (int j = 0; j < n - i - 1; j++) {
            if (arr[j] > arr[j + 1]) {
                int temp = arr[j];
                arr[j] = arr[j + 1];
                arr[j + 1] = temp;
            }
        }
    }
}
"""

PY_INSERTION = '''
def insertion_sort(items):
    """Sort the list in place and return it."""
    for i in range(1, len(items)):
        key = items[i]
        j = i - 1
        while j >= 0 and items[j] > key:
            items[j + 1] = items[j]
            j -= 1
        items[j + 1] = key
    return items
'''

PY_INSERTION_RENAMED = '''
def insertion_sort(values):
    """In-place insertion sort."""
    for idx in range(1, len(values)):
        current = values[idx]
        pos = idx - 1
        while pos >= 0 and values[pos] > current:
            values[pos + 1] = values[pos]
            pos -= 1
        values[pos + 1] = current
    return values
'''

PY_BINARY_SEARCH = """
def binary_search(arr, target):
    low, high = 0, len(arr) - 1
    while low <= high:
        mid = (low + high) // 2
        if arr[mid] == target:
            return mid
        elif arr[mid] < target:
            low = mid + 1
        else:
            high = mid - 1
    return -1
"""

INTRO = (
    "Bubble sort is a simple comparison based sorting algorithm. It repeatedly steps through the list, "
    "compares adjacent elements and swaps them if they are in the wrong order. The implementation below "
    "is written in C++."
)
COMPLEXITY = (
    "The time complexity of bubble sort is quadratic in the worst and average case, because each pass "
    "may need to compare every remaining pair of elements. If the input is already sorted, an optimised "
    "version terminates after a single pass."
)
CONCLUSION = (
    "In conclusion, both algorithms are easy to implement but are not suitable for large inputs. "
    "Insertion sort performs well on nearly sorted data."
)
KEYWORD_PROSE = (
    "If the input is empty, the function should return an empty list. For each class of inputs we import "
    "the data from the lab server and then return to the main loop. While this is simple, the class of "
    "problems is interesting. The value x = 5 is used in the first example and y = 10 in the second one."
)


def _segment_pdf(pdf: bytes, doc_id: str = "d"):
    return segment_document(extract_structured(pdf, "report.pdf", doc_id), doc_id)


def _all_words(text: str) -> set[str]:
    return {w.strip(".,:;()\"'") for w in text.split() if w.strip(".,:;()\"'")}


def _docx_bytes(paragraphs: list[str]) -> bytes:
    from docx import Document as DocxDocument

    doc = DocxDocument()
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# A/B/C. ordinary files are routed by extension
# ---------------------------------------------------------------------------

SPEC_CODE_EXTENSIONS = [
    ".py", ".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".java", ".js", ".jsx", ".ts", ".tsx",
    ".go", ".rb", ".php", ".cs", ".rs", ".kt", ".swift", ".scala", ".sql", ".sh", ".lua",
    ".r", ".pl", ".hs", ".ml",
]


@pytest.mark.parametrize("ext", SPEC_CODE_EXTENSIONS)
def test_every_spec_source_extension_routes_to_code_with_a_language(ext):
    assert detect_file_kind(f"main{ext}") == "code"
    seg = segment_document(extract_structured(b"x = 1\n", f"main{ext}", "d"), "d")
    assert seg.has_code and not seg.has_text
    assert seg.code_segments()[0].language is not None


@pytest.mark.parametrize("filename, language", [("sol.py", "python"), ("sol.cpp", "cpp")])
def test_source_file_is_one_code_segment_and_never_text(filename, language):
    # Prose-like comments/docstrings must not pull anything into the text pipeline.
    src = b'"""The quick brown fox explains the algorithm in plain English."""\n' + PY_INSERTION.encode()
    if language == "cpp":
        src = b"// The quick brown fox explains the algorithm in plain English.\n" + CPP_BUBBLE.encode()
    seg = segment_document(extract_structured(src, filename, "d"), "d")
    assert [s.segment_type for s in seg.segments] == [SegmentType.CODE]
    assert seg.segments[0].language == language
    assert seg.segments[0].content == src.decode()


@pytest.mark.parametrize("filename", ["notes.txt", "notes.md"])
def test_text_files_with_code_and_fences_stay_entirely_text(filename):
    body = (
        "Here is my answer to question one, explained in words.\n\n"
        "```python\n" + PY_INSERTION.strip() + "\n```\n\n" + CPP_BUBBLE
    ).encode()
    seg = segment_document(extract_structured(body, filename, "d"), "d")
    assert not seg.has_code
    assert all(s.segment_type == SegmentType.TEXT for s in seg.segments)
    assert all(s.language is None for s in seg.segments)
    assert "def insertion_sort" in "".join(s.content for s in seg.segments)


def test_docx_with_code_stays_entirely_text():
    data = _docx_bytes(["My report on sorting.", "def f(x):", "    return x + 1", "int main() { return 0; }"])
    seg = segment_document(extract_structured(data, "report.docx", "d"), "d")
    assert detect_file_kind("report.docx") == "docx"
    assert seg.has_text and not seg.has_code


# ---------------------------------------------------------------------------
# 4. PDF classification
# ---------------------------------------------------------------------------

def test_text_only_pdf_is_text_and_matches_legacy_parser_exactly():
    pdf = make_pdf([paragraph(KEYWORD_PROSE) + paragraph(COMPLEXITY), paragraph(CONCLUSION)])
    extraction = extract_structured(pdf, "essay.pdf", "d")
    seg = segment_document(extraction, "d")
    assert not seg.has_code
    assert {s.page_number for s in seg.segments} == {1, 2}
    # text-pipeline input stays bit-for-bit what DocumentParser produced before
    assert extraction.normalized_text == DocumentParser().parse(pdf, "essay.pdf")


@pytest.mark.parametrize("layout", [mono_block, body_code_block], ids=["monospace", "same-font"])
def test_code_only_pdf_is_code(layout):
    seg = _segment_pdf(make_pdf([layout(PY_BINARY_SEARCH)]))
    assert not seg.has_text
    [code] = seg.code_segments()
    assert code.language == "python"
    # indentation is rebuilt from x-positions, so the snippet parses cleanly
    assert parse_source(code.content, "python").error_count == 0
    assert "        if arr[mid] == target:" in code.content


@pytest.mark.parametrize("layout", [mono_block, body_code_block], ids=["monospace", "same-font"])
def test_mixed_pdf_preserves_order_pages_and_languages(layout):
    pdf = make_pdf([
        paragraph(INTRO) + layout(CPP_BUBBLE) + [None] + paragraph(COMPLEXITY),
        ["The following Python code implements insertion sort:", None] + layout(PY_INSERTION) + [None]
        + paragraph(CONCLUSION),
    ])
    seg = _segment_pdf(pdf)
    shape = [(s.segment_type.value, s.page_number, s.language) for s in seg.segments]
    assert shape == [
        ("text", 1, None), ("code", 1, "cpp"), ("text", 1, None),
        ("text", 2, None), ("code", 2, "python"), ("text", 2, None),
    ]
    assert [s.sequence for s in seg.segments] == list(range(6))
    text = "\n".join(s.content for s in seg.text_segments())
    assert "bubbleSort" not in text and "def insertion_sort" not in text
    assert "written in C++." in text  # prose next to code stays prose
    cpp, py = seg.code_segments()
    assert cpp.content.startswith("void bubbleSort(int arr[], int n) {")
    assert cpp.bboxes and cpp.bboxes[0]["page"] == 1
    assert py.classification == "code" and py.classification_score >= 0.55


def test_code_spanning_a_page_break_is_one_segment():
    lines = mono_block(PY_INSERTION + "\n" + PY_BINARY_SEARCH)
    filler = [None] * 40  # push the listing to the bottom of page 1
    pdf = make_pdf([paragraph("Two helper functions:") + filler + lines[:9],
                    lines[9:] + [None] + paragraph(CONCLUSION)], page_numbers=True)
    seg = _segment_pdf(pdf)
    [code] = seg.code_segments()
    assert (code.page_number, code.page_end) == (1, 2)
    assert "Page 1 of 2" not in code.content  # footer is not part of the code
    assert parse_source(code.content, "python").error_count == 0


def test_prose_with_code_keywords_is_not_code():
    seg = _segment_pdf(make_pdf([paragraph(KEYWORD_PROSE) + paragraph(KEYWORD_PROSE)]))
    assert not seg.has_code


def test_program_output_in_monospace_is_not_code_and_nothing_is_lost():
    output = "Enter the number of elements: 4\nSorted array: 1 3 5 8\nDone in 3 passes"
    pdf = make_pdf([paragraph("The program prints:") + mono_block(output) + [None] + paragraph(CONCLUSION)])
    seg = _segment_pdf(pdf)
    assert not seg.has_code
    kept = _all_words(" ".join(s.content for s in seg.segments))
    assert _all_words(output) <= kept


def test_uncertain_blocks_default_to_text_but_are_preserved_and_flagged():
    # Two short assignment lines in a code font: code-like but far too little
    # evidence to call code with confidence.
    pdf = make_pdf([paragraph(COMPLEXITY) + mono_block("total = 17\nmean = 4.25") + [None] + paragraph(CONCLUSION)])
    seg = _segment_pdf(pdf)
    assert not seg.has_code
    uncertain = [s for s in seg.segments if s.classification == "uncertain"]
    assert uncertain and uncertain[0].segment_type == SegmentType.TEXT
    assert "total = 17" in uncertain[0].content
    assert any("could not be confidently classified" in w for w in seg.warnings)


def test_literal_markdown_fence_in_pdf_is_used_as_a_signal():
    pdf = make_pdf([["Notes printed from markdown:", None, ("```java", "mono"),
                     ("int total = a + b;", "mono"), ("System.out.println(total);", "mono"),
                     ("```", "mono"), None] + paragraph(CONCLUSION)])
    seg = _segment_pdf(pdf)
    [code] = seg.code_segments()
    assert code.language == "java"
    assert "```" not in "".join(s.content for s in seg.segments)


def test_scanned_pdf_without_text_layer_fails_with_clear_message():
    blank = make_pdf([[]])  # a page with no text objects, like a scanned image
    with pytest.raises(EmptyFileError, match="scanned or image-only PDF"):
        extract_structured(blank, "scan.pdf", "d")
    with pytest.raises(EmptyFileError, match="OCR is not supported"):
        validate_pdf_text_layer(blank, "scan.pdf")
    validate_pdf_text_layer(make_pdf([["hello world"]]), "ok.pdf")  # no error


def test_pdf_classifier_works_without_layout_information():
    """A PDF ExtractionResult built without per-line layout (e.g. by other
    callers) still classifies using text structure alone."""
    page = "Intro paragraph that explains the code that follows below.\n\n" + PY_BINARY_SEARCH
    extraction = ExtractionResult(
        document_id="d", filename="x.pdf", detected_file_type="pdf",
        blocks=[ExtractionBlock(text=page, block_index=0, page_number=1)],
    )
    seg = segment_document(extraction, "d")
    assert [s.segment_type for s in seg.segments] == [SegmentType.TEXT, SegmentType.CODE]


# ---------------------------------------------------------------------------
# detection loader (_load_submission)
# ---------------------------------------------------------------------------

class _CountingDocumentService:
    def __init__(self, files: dict[str, tuple[str, bytes]]):
        self.files = files
        self.binary_reads = 0

    async def get_document(self, document_id):
        return {"id": document_id, "filename": self.files[document_id][0]}

    async def get_document_binary_content(self, document_id):
        self.binary_reads += 1
        return self.files[document_id][1]

    async def get_document_content(self, document_id):  # must no longer be needed
        raise AssertionError("legacy re-read of the file from storage")


def _load(files, doc_id, prefetched=True):
    svc = object.__new__(DetectionOrchestrationService)  # skip DB-bound __init__
    svc.document_service = _CountingDocumentService(files)
    kwargs = {"binary_content": files[doc_id][1]} if prefetched else {}
    doc, seg = asyncio.run(svc._load_submission({"document_id": doc_id, "student_id": doc_id}, **kwargs))
    return doc, seg, svc.document_service.binary_reads


def test_loader_reads_storage_once_and_extracts_pdf_once(monkeypatch):
    import pdfplumber

    opens = {"n": 0}
    real_open = pdfplumber.open

    def counting_open(*args, **kwargs):
        opens["n"] += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(pdfplumber, "open", counting_open)
    pdf = make_pdf([paragraph(KEYWORD_PROSE)])
    doc, seg, reads = _load({"p": ("essay.pdf", pdf)}, "p")
    assert reads == 0  # bytes were handed in by the job loop
    assert opens["n"] == 1  # one pdfplumber pass for segmentation AND text
    assert doc.content == DocumentParser().parse(pdf, "essay.pdf")


def test_loader_mixed_pdf_sends_only_prose_to_text_pipeline():
    pdf = make_pdf([paragraph(INTRO) + mono_block(CPP_BUBBLE) + [None] + paragraph(COMPLEXITY)])
    doc, seg, _ = _load({"p": ("lab.pdf", pdf)}, "p")
    assert seg.has_code and seg.code_segments()[0].language == "cpp"
    assert "Bubble sort is a simple" in doc.content
    assert "arr[j + 1]" not in doc.content


def test_loader_text_only_markdown_is_no_longer_dropped():
    md = b"# Essay\n\nRivers have shaped human settlement for thousands of years.\n"
    doc, seg, reads = _load({"m": ("essay.md", md)}, "m", prefetched=False)
    assert reads == 1
    assert doc is not None and "Rivers have shaped" in doc.content
    assert not seg.has_code


def test_loader_txt_with_code_goes_to_text_pipeline_verbatim():
    data = b"def f(x):\n    return x + 1\n"
    doc, seg, _ = _load({"t": ("answer.txt", data)}, "t")
    assert not seg.has_code
    assert doc.content == DocumentParser().parse(data, "answer.txt")


def test_loader_skips_scanned_pdf_gracefully():
    doc, seg, _ = _load({"s": ("scan.pdf", make_pdf([[]]))}, "s")
    assert doc is None and seg is None


# ---------------------------------------------------------------------------
# end-to-end: PDF code portions reach the code pipeline
# ---------------------------------------------------------------------------

def _detect(files: dict[str, tuple[str, bytes]]):
    documents, segmented = [], {}
    for doc_id in files:
        doc, seg, _ = _load(files, doc_id)
        documents.append(doc)
        segmented[doc_id] = seg
    text_results = PlagiarismDetector(PlagiarismConfig()).detect(documents)
    return unify_results(text_results, segmented)


def test_copied_code_inside_pdfs_is_detected_by_code_pipeline():
    def report(code):
        return make_pdf([paragraph("My insertion sort implementation for the lab:") + mono_block(code)
                         + [None] + paragraph("It was tested on random arrays.")])

    files = {
        "a": ("a.pdf", report(PY_INSERTION)),
        "b": ("b.pdf", report(PY_INSERTION_RENAMED)),  # renamed-variable copy
        "c": ("c.pdf", report(PY_BINARY_SEARCH)),
    }
    results, evidence = _detect(files)
    assert evidence["a"]["b"]["code_score"] > 0.6
    assert evidence["a"]["b"]["code_score"] > (evidence["a"]["c"]["code_score"] or 0.0)
    assert evidence["a"]["b"]["segment_pairs"][0]["segment_a_pages"] == [1, 1]


def test_code_in_pdf_is_compared_with_code_in_py_file():
    files = {
        "pdf": ("report.pdf", make_pdf([paragraph("Solution:") + mono_block(PY_INSERTION)])),
        "py": ("solution.py", PY_INSERTION_RENAMED.encode()),
        "other": ("other.py", PY_BINARY_SEARCH.encode()),
    }
    _, evidence = _detect(files)
    assert evidence["pdf"]["py"]["code_score"] > evidence["pdf"]["other"]["code_score"]


def test_zip_containing_mixed_pdfs_runs_both_pipelines():
    def zipped(code):
        pdf = make_pdf([paragraph(INTRO) + mono_block(code) + [None] + paragraph(COMPLEXITY)])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("lab/report.pdf", pdf)
        return buf.getvalue()

    inputs = [
        ZipSubmissionInput("sa", "alice", "alice.zip", zipped(PY_INSERTION)),
        ZipSubmissionInput("sb", "bob", "bob.zip", zipped(PY_INSERTION_RENAMED)),
        ZipSubmissionInput("sc", "carol", "carol.zip", zipped(PY_BINARY_SEARCH)),
    ]
    results, aggregation = run_zip_aware_detection(inputs)
    assert set(results) == {"sa", "sb", "sc"}
    assert results["sa"][1]["sb"][1] > results["sa"][1]["sc"][1]
    assert aggregation["sa"]["status"] != "insufficient"


# ---------------------------------------------------------------------------
# upload endpoint
# ---------------------------------------------------------------------------

def _token(user_id="stu1", role="student") -> str:
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg({'user_id': user_id, 'role': role})}.sig"


@pytest.fixture()
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.v1 import submissions as sub_api

    uploaded: list[str] = []

    async def get_assignment(_id):
        return {"id": _id, "class_id": "c1", "due_date": None}

    async def get_class(_id):
        return {"id": _id, "students": ["stu1"]}

    async def upload_document(filename, content_type, file_content, owner_id=None):
        uploaded.append(filename)
        return {"id": "doc1", "filename": filename}

    async def submit_assignment(assignment_id, student_id, document_id=None, **kwargs):
        return {"id": "sub1"}

    monkeypatch.setattr(sub_api.assignment_service, "get_assignment", get_assignment)
    monkeypatch.setattr(sub_api.class_service, "get_class", get_class)
    monkeypatch.setattr(sub_api.document_service, "upload_document", upload_document)
    monkeypatch.setattr(sub_api.submission_service, "submit_assignment", submit_assignment)
    app = FastAPI()
    app.include_router(sub_api.router)
    c = TestClient(app)
    c.uploaded = uploaded  # type: ignore[attr-defined]
    return c


def _post(client, filename, content):
    return client.post(
        "/assignments/a1/submit",
        files={"file": (filename, content, "application/pdf")},
        headers={"Authorization": f"Bearer {_token()}"},
    )


def test_upload_rejects_scanned_pdf_with_clear_message(client):
    resp = _post(client, "scan.pdf", make_pdf([[]]))
    assert resp.status_code == 400
    assert "OCR is not supported" in resp.json()["detail"]
    assert client.uploaded == []


def test_upload_rejects_corrupt_pdf_and_accepts_text_pdf(client):
    assert _post(client, "bad.pdf", b"%PDF-1.4 not really a pdf").status_code == 400
    resp = _post(client, "ok.pdf", make_pdf([paragraph(INTRO)]))
    assert resp.status_code == 201, resp.text
    assert client.uploaded == ["ok.pdf"]
