"""Part 16.6 — end-to-end integration tests through `unify_results()`,
covering all three submission-batch shapes the spec requires: text-only,
code-only, and mixed (some submissions with both text and code).

Mixed text+code submissions are PDFs: PDFs (and notebooks) are the only
formats that get content-level code/text separation; an ordinary .md/.txt
is routed to the text pipeline as a whole by its extension.

These mirror how `detection_orchestration_service._load_submission`
builds a `Document` + `SegmentedDocument` pair for the text and code
pipelines respectively, so the behavior exercised here matches what a real
detection job does.
"""

from __future__ import annotations

from app.plagiarism.common.segmentation import segment_document
from app.plagiarism.orchestration.pipeline import unify_results
from app.services.detection_service import PlagiarismConfig, PlagiarismDetector
from app.services.document_service import Document
from app.storage.docx_parser import DocumentParser
from app.storage.structured_extractor import extract_structured
from pdf_helpers import make_pdf, mono_block, paragraph


def _load(doc_id: str, filename: str, content):
    """Mirrors `_load_submission`'s logic for building (Document, SegmentedDocument)."""
    data = content if isinstance(content, bytes) else content.encode("utf-8")
    extraction = extract_structured(data, filename, doc_id)
    segmented = segment_document(extraction, doc_id)
    if segmented.has_code:
        joined_text = "\n\n".join(
            s.content for s in segmented.text_segments() if s.content.strip()
        )
        text_content = DocumentParser._normalize_text(joined_text) if joined_text else ""
    elif extraction.normalized_text is not None:
        text_content = extraction.normalized_text
    else:
        text_content = DocumentParser._normalize_text(extraction.full_text)
    return Document(id=doc_id, filename=filename, content=text_content), segmented


def _run(docs_raw: dict[str, tuple[str, str]]):
    documents = []
    segmented_docs = {}
    for doc_id, (filename, content) in docs_raw.items():
        doc, seg = _load(doc_id, filename, content)
        documents.append(doc)
        segmented_docs[doc_id] = seg
    text_results = PlagiarismDetector(PlagiarismConfig()).detect(documents)
    return unify_results(text_results, segmented_docs)


# ---------------------------------------------------------------------------
# Case 1: text-only batch
# ---------------------------------------------------------------------------

TEXT_ESSAY_A = """
The industrial revolution transformed manufacturing processes across
Europe, introducing mechanized production and dramatically increasing
output in textile and iron industries during the eighteenth and
nineteenth centuries.
""".strip()

TEXT_ESSAY_B_COPIED = """
The industrial revolution transformed manufacturing processes across
Europe, introducing mechanized production and dramatically increasing
output in textile and iron industries during the eighteenth and
nineteenth centuries.
""".strip()

TEXT_ESSAY_C_UNRELATED = """
Coral reefs support roughly a quarter of all marine species despite
covering less than one percent of the ocean floor, making them one of the
most biodiverse ecosystems on the planet.
""".strip()


def test_case_text_only_batch_detects_copied_essay():
    unified, evidence = _run({
        "s1": ("essay1.txt", TEXT_ESSAY_A),
        "s2": ("essay2.txt", TEXT_ESSAY_B_COPIED),
        "s3": ("essay3.txt", TEXT_ESSAY_C_UNRELATED),
    })
    _, group1, score1 = unified["s1"]
    assert group1["s2"][1] > group1["s3"][1]
    # No code anywhere -> every code_evidence entry has no usable code score.
    for per_target in evidence.values():
        for entry in per_target.values():
            assert entry["code_score"] is None


# ---------------------------------------------------------------------------
# Case 2: code-only batch (the previously-broken scenario)
# ---------------------------------------------------------------------------

CODE_SOLUTION_A = """
def merge_sort(arr):
    if len(arr) <= 1:
        return arr
    mid = len(arr) // 2
    left = merge_sort(arr[:mid])
    right = merge_sort(arr[mid:])
    return merge(left, right)

def merge(left, right):
    result = []
    i = j = 0
    while i < len(left) and j < len(right):
        if left[i] <= right[j]:
            result.append(left[i])
            i += 1
        else:
            result.append(right[j])
            j += 1
    result.extend(left[i:])
    result.extend(right[j:])
    return result
"""

CODE_SOLUTION_B_RENAMED = """
def merge_sort(data):
    if len(data) <= 1:
        return data
    midpoint = len(data) // 2
    left_half = merge_sort(data[:midpoint])
    right_half = merge_sort(data[midpoint:])
    return merge(left_half, right_half)

def merge(left, right):
    output = []
    x = y = 0
    while x < len(left) and y < len(right):
        if left[x] <= right[y]:
            output.append(left[x])
            x += 1
        else:
            output.append(right[y])
            y += 1
    output.extend(left[x:])
    output.extend(right[y:])
    return output
"""

CODE_SOLUTION_C_INDEPENDENT = """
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


def test_case_code_only_batch_detects_copied_submission_with_no_text_content():
    unified, evidence = _run({
        "p1": ("sol1.py", CODE_SOLUTION_A),
        "p2": ("sol2.py", CODE_SOLUTION_B_RENAMED),
        "p3": ("sol3.py", CODE_SOLUTION_C_INDEPENDENT),
    })
    _, group1, score1 = unified["p1"]
    # p1 vs p2 (renamed copy) must score far higher than p1 vs p3 (independent).
    assert group1["p2"][1] > 0.5
    assert group1["p3"][1] < group1["p2"][1]
    assert score1 > unified["p3"][2]

    # code_evidence must carry real AST/token breakdown for the copied pair.
    p1_p2_evidence = evidence["p1"]["p2"]
    assert p1_p2_evidence["code_score"] is not None
    assert p1_p2_evidence["code_score"] > 0.5


def test_case_code_only_batch_independent_solutions_score_low():
    unified, _ = _run({
        "p1": ("a.py", CODE_SOLUTION_A),
        "p3": ("c.py", CODE_SOLUTION_C_INDEPENDENT),
    })
    _, group1, _ = unified["p1"]
    assert group1["p3"][1] < 0.35


# ---------------------------------------------------------------------------
# Case 3: mixed batch -- some submissions have both a text report and code
# ---------------------------------------------------------------------------

def _mixed_report_pdf(title: str, essay: str, intro: str, code: str, outro: str) -> bytes:
    return make_pdf([
        [title, None] + paragraph(essay) + paragraph(intro) + mono_block(code) + [None] + paragraph(outro)
    ])


MIXED_REPORT_A = _mixed_report_pdf(
    "Lab Report: Sorting Algorithms", TEXT_ESSAY_A,
    "Below is my merge sort implementation:", CODE_SOLUTION_A,
    "I tested it on several inputs and confirmed correct ordering.",
)
MIXED_REPORT_B_COPIED = _mixed_report_pdf(
    "Lab Report: Sorting Algorithms", TEXT_ESSAY_B_COPIED,
    "Below is my merge sort implementation:", CODE_SOLUTION_B_RENAMED,
    "I tested it on several inputs and confirmed correct ordering.",
)
MIXED_REPORT_C_INDEPENDENT = _mixed_report_pdf(
    "Lab Report: Search Algorithms", TEXT_ESSAY_C_UNRELATED,
    "Below is my binary search implementation:", CODE_SOLUTION_C_INDEPENDENT,
    "I tested it and it works for sorted arrays.",
)


def test_case_mixed_batch_detects_both_text_and_code_copying():
    unified, evidence = _run({
        "m1": ("report1.pdf", MIXED_REPORT_A),
        "m2": ("report2.pdf", MIXED_REPORT_B_COPIED),
        "m3": ("report3.pdf", MIXED_REPORT_C_INDEPENDENT),
    })
    _, group1, _ = unified["m1"]
    assert group1["m2"][1] > group1["m3"][1]
    assert group1["m2"][1] > 0.4

    m1_m2 = evidence["m1"]["m2"]
    assert m1_m2["code_score"] is not None
    assert m1_m2["code_score"] > 0.5
    # PDF code evidence points back at the source pages.
    assert all(sp["segment_a_pages"] == [1, 1] for sp in m1_m2["segment_pairs"])


def test_case_mixed_batch_text_only_submission_combined_with_code_submission():
    # One submission is pure text (no code at all), the other is mixed.
    # Since t1 has no code segments, code_weight for t1 is inherently 0
    # (Part 7.1 Case A) -- this pair's comparison, if it appears at all,
    # must be governed purely by the existing text pipeline's own
    # candidate-filtering decision, never synthesized by the code pipeline
    # (which the text-regression tests in test_text_regression.py already
    # guarantee is the case for a text-only side of a pair).
    from app.plagiarism.orchestration.pipeline import _text_code_weights

    extraction_t1 = extract_structured(TEXT_ESSAY_A.encode("utf-8"), "essay.txt", "t1")
    seg_t1 = segment_document(extraction_t1, "t1")
    text_weight, code_weight = _text_code_weights(seg_t1)
    assert code_weight == 0.0
    assert text_weight == 1.0

    unified, evidence = _run({
        "t1": ("essay.txt", TEXT_ESSAY_A),
        "m2": ("report2.pdf", MIXED_REPORT_B_COPIED),
    })
    _, group_t1, score_t1 = unified["t1"]
    # If the text pipeline did surface this pair, it must carry no code
    # evidence at all (t1 has none to contribute).
    if "m2" in group_t1:
        assert evidence["t1"]["m2"]["code_score"] is None


def test_unified_scores_always_stay_within_valid_bounds():
    unified, _ = _run({
        "a": ("a.py", CODE_SOLUTION_A),
        "b": ("b.py", CODE_SOLUTION_B_RENAMED),
        "c": ("c.pdf", MIXED_REPORT_C_INDEPENDENT),
        "d": ("d.txt", TEXT_ESSAY_C_UNRELATED),
    })
    for doc_id, (_, group, overall) in unified.items():
        assert 0.0 <= overall <= 100.0
        for target_id, (_, pair_score) in group.items():
            assert 0.0 <= pair_score <= 1.0
