"""Jupyter notebook (.ipynb) support: extraction, segmentation, the real
single-file load path, ZIP-contained notebooks, and the upload endpoint."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.plagiarism.common.models import SegmentType
from app.plagiarism.common.segmentation import segment_document
from app.plagiarism.orchestration.pipeline import unify_results
from app.services.detection_orchestration_service import DetectionOrchestrationService
from app.services.detection_service import PlagiarismConfig, PlagiarismDetector
from app.storage.docx_parser import CorruptedFileError, EmptyFileError, FileParseError
from app.storage.structured_extractor import detect_file_kind, extract_structured
from app.zipsubmission.zip_orchestration import ZipSubmissionInput, run_zip_aware_detection


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def code_cell(src, outputs=None):
    return {
        "cell_type": "code",
        "execution_count": 1,
        "metadata": {},
        "outputs": outputs or [],
        "source": src,
    }


def md_cell(src):
    return {"cell_type": "markdown", "metadata": {}, "source": src}


def notebook(cells, language="python", **extra):
    nb = {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": language, "name": "python3"},
            "language_info": {"name": language},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    nb.update(extra)
    return nb


def to_bytes(nb) -> bytes:
    return json.dumps(nb).encode("utf-8")


SORT_CODE = [
    "def bubble_sort(values):\n",
    "    items = list(values)\n",
    "    n = len(items)\n",
    "    for i in range(n):\n",
    "        for j in range(0, n - i - 1):\n",
    "            if items[j] > items[j + 1]:\n",
    "                items[j], items[j + 1] = items[j + 1], items[j]\n",
    "    return items\n",
]

SORT_CODE_RENAMED = [
    "def order_numbers(data):\n",
    "    result = list(data)\n",
    "    size = len(result)\n",
    "    for a in range(size):\n",
    "        for b in range(0, size - a - 1):\n",
    "            if result[b] > result[b + 1]:\n",
    "                result[b], result[b + 1] = result[b + 1], result[b]\n",
    "    return result\n",
]

OTHER_CODE = [
    "import json\n",
    "\n",
    "class Inventory:\n",
    "    def __init__(self):\n",
    "        self.stock = {}\n",
    "\n",
    "    def add(self, name, qty):\n",
    "        self.stock[name] = self.stock.get(name, 0) + qty\n",
    "\n",
    "    def dump(self):\n",
    "        return json.dumps(self.stock)\n",
]


# --------------------------------------------------------------------------
# file-kind detection
# --------------------------------------------------------------------------

def test_ipynb_is_detected_as_notebook_kind():
    assert detect_file_kind("lab1.ipynb") == "notebook"
    assert detect_file_kind("LAB1.IPYNB") == "notebook"


def test_existing_kinds_unchanged():
    assert detect_file_kind("a.py") == "code"
    assert detect_file_kind("a.txt") == "txt"
    assert detect_file_kind("a.pdf") == "pdf"
    assert detect_file_kind("a.docx") == "docx"
    assert detect_file_kind("a.weird") == "other"


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------

def test_code_cells_are_merged_into_one_code_block_in_order():
    nb = notebook([
        code_cell("x = 1\n"),
        md_cell("# Heading\nSome explanation of the approach."),
        code_cell(["y = x + 1\n", "print(y)"]),
    ])
    result = extract_structured(to_bytes(nb), "lab.ipynb", "doc1")
    assert result.detected_file_type == "notebook"

    code_blocks = [b for b in result.blocks if b.kind == "code"]
    text_blocks = [b for b in result.blocks if b.kind == "text"]
    assert len(code_blocks) == 1
    assert code_blocks[0].language == "python"
    assert code_blocks[0].text == "x = 1\n\ny = x + 1\nprint(y)"
    assert len(text_blocks) == 1
    assert "Some explanation" in text_blocks[0].text


def test_outputs_metadata_and_raw_cells_are_ignored():
    image_output = {
        "output_type": "display_data",
        "data": {"image/png": base64.b64encode(b"\x89PNG" * 500).decode()},
        "metadata": {},
    }
    nb = notebook([
        code_cell("value = 42", outputs=[image_output]),
        {"cell_type": "raw", "metadata": {}, "source": "RAW CELL CONTENT"},
    ])
    result = extract_structured(to_bytes(nb), "lab.ipynb")
    joined = "\n".join(b.text for b in result.blocks)
    assert "value = 42" in joined
    assert "RAW CELL CONTENT" not in joined
    assert "iVBOR" not in joined and "image/png" not in joined


def test_ipython_magics_and_shell_escapes_are_stripped_from_python_cells():
    nb = notebook([
        code_cell("%matplotlib inline\nimport math\n!pip install numpy\nprint(math.pi)"),
        code_cell("%%time\ntotal = sum(range(10))"),
        code_cell("%%bash\necho hello\nls -la"),
        code_cell("flag = 3 != 4\nmod = 7\nmod = (mod\n   % 2)"),
    ])
    result = extract_structured(to_bytes(nb), "lab.ipynb")
    code = next(b for b in result.blocks if b.kind == "code").text
    assert "%matplotlib" not in code and "pip install" not in code
    assert "import math" in code and "print(math.pi)" in code
    assert "total = sum(range(10))" in code and "%%time" not in code
    assert "echo hello" not in code  # non-Python cell magic cell dropped whole
    assert "flag = 3 != 4" in code  # '!=' is not a shell escape
    assert "% 2)" in code  # a continuation line starting with '%' is not a magic
    assert any("cell-magic" in w for w in result.warnings)


def test_stripped_code_still_parses_as_python():
    from app.plagiarism.code.languages import parse_source

    nb = notebook([code_cell("%matplotlib inline\nimport math\n!ls\nprint(math.pi)")])
    result = extract_structured(to_bytes(nb), "lab.ipynb")
    code = next(b for b in result.blocks if b.kind == "code").text
    outcome = parse_source(code, "python")
    assert outcome.has_syntax_errors is False


def test_utf8_bom_and_non_ascii_are_handled():
    nb = notebook([md_cell("Résumé of the experiment — naïve approach"), code_cell("name = 'José'")])
    raw = b"\xef\xbb\xbf" + json.dumps(nb, ensure_ascii=False).encode("utf-8")
    result = extract_structured(raw, "lab.ipynb")
    joined = "\n".join(b.text for b in result.blocks)
    assert "Résumé" in joined and "José" in joined


def test_nbformat_v3_worksheets_supported():
    nb = {
        "nbformat": 3,
        "metadata": {"language": "python"},
        "worksheets": [{"cells": [
            {"cell_type": "code", "language": "python", "input": ["a = 1\n", "b = 2"], "outputs": []},
            {"cell_type": "heading", "level": 1, "source": ["Title"]},
        ]}],
    }
    result = extract_structured(to_bytes(nb), "old.ipynb")
    assert next(b for b in result.blocks if b.kind == "code").text == "a = 1\nb = 2"
    assert any(b.kind == "text" and b.text == "Title" for b in result.blocks)


def test_missing_language_metadata_defaults_to_python():
    nb = {"cells": [code_cell("z = 1")], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    result = extract_structured(to_bytes(nb), "lab.ipynb")
    assert next(b for b in result.blocks if b.kind == "code").language == "python"


def test_unsupported_kernel_language_is_flagged_not_misparsed():
    nb = notebook([code_cell("x = [1, 2, 3]")], language="julia")
    result = extract_structured(to_bytes(nb), "lab.ipynb")
    code_block = next(b for b in result.blocks if b.kind == "code")
    assert code_block.language is None
    assert any("not supported" in w for w in result.warnings)
    # ...and a supported non-Python kernel keeps its own grammar (no Python cleanup applied)
    r_nb = notebook([code_cell("%in% <- 1")], language="R")
    r_block = next(b for b in extract_structured(to_bytes(r_nb), "r.ipynb").blocks if b.kind == "code")
    assert r_block.language == "r" and r_block.text == "%in% <- 1"


def test_large_notebook_with_embedded_images_is_accepted():
    # >10 MB of base64 image output but only a few bytes of real source.
    big_output = {"output_type": "display_data", "data": {"image/png": "A" * 12_000_000}, "metadata": {}}
    nb = notebook([code_cell("print('hi')", outputs=[big_output])])
    raw = to_bytes(nb)
    assert len(raw) > 10_000_000
    result = extract_structured(raw, "lab.ipynb")
    assert next(b for b in result.blocks if b.kind == "code").text == "print('hi')"


@pytest.mark.parametrize("payload", [b"not json at all", b"{\"cells\": ", b"[1, 2, 3]", b"\"str\""])
def test_invalid_notebook_json_raises_corrupted(payload):
    with pytest.raises(CorruptedFileError):
        extract_structured(payload, "bad.ipynb")


@pytest.mark.parametrize(
    "nb",
    [
        {"cells": [], "metadata": {}, "nbformat": 4},
        {"metadata": {}, "nbformat": 4},
        notebook([code_cell("   \n"), md_cell("")]),
        notebook([{"cell_type": "raw", "source": "only raw"}]),
    ],
)
def test_empty_notebooks_raise_empty(nb):
    with pytest.raises(EmptyFileError):
        extract_structured(to_bytes(nb), "empty.ipynb")


def test_oversized_notebook_rejected():
    from app.storage import structured_extractor as se

    original = se.MAX_NOTEBOOK_BYTES
    se.MAX_NOTEBOOK_BYTES = 100
    try:
        with pytest.raises(FileParseError):
            extract_structured(to_bytes(notebook([code_cell("x = 1\n" * 50)])), "big.ipynb")
    finally:
        se.MAX_NOTEBOOK_BYTES = original


# --------------------------------------------------------------------------
# segmentation
# --------------------------------------------------------------------------

def test_segmentation_splits_code_and_text_cells():
    nb = notebook([md_cell("Intro text for the lab report."), code_cell(SORT_CODE)])
    extraction = extract_structured(to_bytes(nb), "lab.ipynb", "d1")
    seg = segment_document(extraction, "d1")

    assert seg.has_code and seg.has_text
    code = seg.code_segments()
    assert len(code) == 1 and code[0].language == "python"
    assert "def bubble_sort" in code[0].content
    assert all(s.segment_type == SegmentType.TEXT for s in seg.text_segments())
    assert all(s.document_id == "d1" for s in seg.segments)


def test_markdown_fences_inside_markdown_cells_stay_text():
    nb = notebook([md_cell("Example:\n```python\nprint('doc only')\n```"), code_cell("real = 1")])
    seg = segment_document(extract_structured(to_bytes(nb), "lab.ipynb", "d"), "d")
    assert len(seg.code_segments()) == 1
    assert seg.code_segments()[0].content == "real = 1"


def test_markdown_only_notebook_has_no_code_segments():
    nb = notebook([md_cell("Only prose here, describing the experiment in detail.")])
    seg = segment_document(extract_structured(to_bytes(nb), "lab.ipynb", "d"), "d")
    assert seg.has_text and not seg.has_code


# --------------------------------------------------------------------------
# real single-file load path + detection
# --------------------------------------------------------------------------

class _StubDocumentService:
    def __init__(self, files: dict[str, tuple[str, bytes]]):
        self.files = files

    async def get_document(self, document_id):
        name, _ = self.files[document_id]
        return {"id": document_id, "filename": name}

    async def get_document_binary_content(self, document_id):
        return self.files[document_id][1]

    async def get_document_content(self, document_id):  # legacy parser path
        from app.storage.docx_parser import get_parser

        name, data = self.files[document_id]
        return get_parser().parse(data, name)


def _service(files):
    svc = object.__new__(DetectionOrchestrationService)  # skip DB-bound __init__
    svc.document_service = _StubDocumentService(files)
    return svc


def _load(files, doc_id):
    svc = _service(files)
    return asyncio.run(svc._load_submission({"document_id": doc_id, "student_id": doc_id}))


def test_load_submission_notebook_with_code_goes_to_code_pipeline():
    nb = notebook([md_cell("Bubble sort write-up for the lab."), code_cell(SORT_CODE)])
    doc, segmented = _load({"n1": ("lab.ipynb", to_bytes(nb))}, "n1")
    assert segmented is not None and segmented.has_code
    assert segmented.code_segments()[0].language == "python"
    # the text pipeline only ever sees the markdown prose, never JSON/code
    assert "bubble sort write-up" in doc.content.lower()
    assert "def " not in doc.content and "nbformat" not in doc.content


def test_load_submission_code_only_notebook_still_loads():
    nb = notebook([code_cell(SORT_CODE)])
    doc, segmented = _load({"n1": ("lab.ipynb", to_bytes(nb))}, "n1")
    assert doc is not None and doc.content == ""
    assert segmented.has_code


def test_load_submission_markdown_only_notebook_uses_text_pipeline():
    nb = notebook([md_cell("This notebook only contains written analysis of results.")])
    doc, segmented = _load({"n1": ("lab.ipynb", to_bytes(nb))}, "n1")
    assert doc is not None
    assert "written analysis" in doc.content
    assert not segmented.has_code


def test_load_submission_corrupt_notebook_is_skipped_not_crashing():
    doc, segmented = _load({"n1": ("lab.ipynb", b"{broken")}, "n1")
    assert doc is None and segmented is None


def test_plain_text_submission_path_unchanged():
    doc, segmented = _load({"t1": ("essay.txt", b"A plain essay about rivers and valleys.")}, "t1")
    assert doc is not None and "rivers" in doc.content
    assert segmented is not None and not segmented.has_code


def test_detection_copied_notebook_scores_far_above_independent_one():
    files = {
        "a": ("a.ipynb", to_bytes(notebook([code_cell(SORT_CODE)]))),
        "b": ("b.ipynb", to_bytes(notebook([code_cell(SORT_CODE_RENAMED)]))),  # renamed copy
        "c": ("c.ipynb", to_bytes(notebook([code_cell(OTHER_CODE)]))),
    }
    documents, segmented_docs = [], {}
    for doc_id in files:
        doc, seg = _load(files, doc_id)
        documents.append(doc)
        segmented_docs[doc_id] = seg

    text_results = PlagiarismDetector(PlagiarismConfig()).detect(documents)
    results, _evidence = unify_results(text_results, segmented_docs)

    def pair(x, y):
        return results[x][1][y][1] if y in results[x][1] else 0.0

    assert results["a"][2] > results["c"][2]
    assert pair("a", "b") > pair("a", "c")
    # pairwise values are 0-1 fractions, overall scores are 0-100
    assert pair("a", "b") > 0.8  # variable-renamed copy must be flagged
    assert pair("a", "c") < 0.4  # unrelated code must not be
    assert results["a"][2] > 80 and results["c"][2] < 40


def test_notebook_and_py_file_with_same_code_are_compared_by_code_pipeline():
    """A student can't dodge detection by exporting the same code as .ipynb vs .py."""
    py_source = "".join(SORT_CODE)
    files = {
        "a": ("a.ipynb", to_bytes(notebook([code_cell(SORT_CODE)]))),
        "b": ("b.py", py_source.encode()),
        "c": ("c.py", "".join(OTHER_CODE).encode()),
    }
    documents, segmented_docs = [], {}
    for doc_id in files:
        doc, seg = _load(files, doc_id)
        documents.append(doc)
        segmented_docs[doc_id] = seg
    text_results = PlagiarismDetector(PlagiarismConfig()).detect(documents)
    results, _ = unify_results(text_results, segmented_docs)

    def pair(x, y):
        return results[x][1][y][1] if y in results[x][1] else 0.0

    assert pair("a", "b") > pair("a", "c")


# --------------------------------------------------------------------------
# ZIP containing notebooks
# --------------------------------------------------------------------------

def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_zip_with_notebooks_runs_code_pipeline():
    inputs = [
        ZipSubmissionInput("sa", "alice", "alice.zip", _zip({"lab.ipynb": to_bytes(notebook([code_cell(SORT_CODE)]))})),
        ZipSubmissionInput("sb", "bob", "bob.zip", _zip({"lab.ipynb": to_bytes(notebook([code_cell(SORT_CODE_RENAMED)]))})),
        ZipSubmissionInput("sc", "carol", "carol.zip", _zip({"lab.ipynb": to_bytes(notebook([code_cell(OTHER_CODE)]))})),
    ]
    results, aggregation = run_zip_aware_detection(inputs)
    assert set(results) == {"sa", "sb", "sc"}

    def pair(x, y):
        return results[x][1][y][1] if y in results[x][1] else 0.0

    assert pair("sa", "sb") > pair("sa", "sc")


def test_zip_with_corrupt_notebook_does_not_abort_submission():
    inputs = [
        ZipSubmissionInput("sa", "alice", "alice.zip", _zip({
            "lab.ipynb": b"{broken", "notes.txt": b"Some valid notes about the lab and its results. " * 5})),
        ZipSubmissionInput("sb", "bob", "bob.zip", _zip({
            "notes.txt": b"Some valid notes about the lab and its results. " * 5})),
    ]
    results, _ = run_zip_aware_detection(inputs)
    assert set(results) == {"sa", "sb"}


# --------------------------------------------------------------------------
# upload endpoint
# --------------------------------------------------------------------------

def _token(user_id="stu1", role="student") -> str:
    def seg(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{seg({'alg': 'none'})}.{seg({'user_id': user_id, 'role': role})}.sig"


@pytest.fixture()
def client(monkeypatch):
    from app.api.v1 import submissions as sub_api

    uploaded: list[dict] = []

    async def get_assignment(_id):
        return {"id": _id, "class_id": "c1", "due_date": None}

    async def get_class(_id):
        return {"id": _id, "students": ["stu1"]}

    async def upload_document(filename, content_type, file_content, owner_id=None):
        uploaded.append({"filename": filename, "content_type": content_type, "size": len(file_content)})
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


def _post(client, filename, content, content_type="application/octet-stream"):
    return client.post(
        "/assignments/a1/submit",
        files={"file": (filename, content, content_type)},
        headers={"Authorization": f"Bearer {_token()}"},
    )


def test_upload_valid_notebook_is_accepted_even_with_empty_mime(client):
    resp = _post(client, "lab.ipynb", to_bytes(notebook([code_cell(SORT_CODE)])), content_type="")
    assert resp.status_code == 201, resp.text
    assert client.uploaded[0]["filename"] == "lab.ipynb"


def test_upload_valid_notebook_with_ipynb_mime_is_accepted(client):
    resp = _post(client, "lab.ipynb", to_bytes(notebook([code_cell("x = 1")])), "application/x-ipynb+json")
    assert resp.status_code == 201, resp.text


def test_upload_corrupt_notebook_rejected_with_clear_400(client):
    resp = _post(client, "lab.ipynb", b"{not json")
    assert resp.status_code == 400
    assert "Invalid notebook" in resp.json()["detail"]
    assert client.uploaded == []  # nothing stored


def test_upload_empty_notebook_rejected_with_400(client):
    resp = _post(client, "lab.ipynb", to_bytes({"cells": [], "metadata": {}, "nbformat": 4}))
    assert resp.status_code == 400
    assert client.uploaded == []


def test_upload_of_other_file_types_is_not_affected(client):
    resp = _post(client, "essay.txt", b"hello world, this is plain text", "text/plain")
    assert resp.status_code == 201, resp.text
    # Not JSON, but only .ipynb is validated at upload time:
    resp = _post(client, "notes.txt", b"{not json", "text/plain")
    assert resp.status_code == 201, resp.text
