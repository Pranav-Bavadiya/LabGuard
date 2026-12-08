"""Part 16.1 — document segmentation tests."""

from app.plagiarism.common.segmentation import segment_document
from app.plagiarism.common.models import SegmentType
from app.storage.structured_extractor import extract_structured


def _segment(content: bytes, filename: str, doc_id: str = "doc"):
    extraction = extract_structured(content, filename, doc_id)
    return segment_document(extraction, doc_id)


def test_plain_txt_prose_stays_text_only():
    prose = (
        b"For example, this class of problems is interesting and well studied "
        b"in computer science literature, and many students enjoy working on "
        b"it as a weekend project or for fun during the semester."
    )
    seg = _segment(prose, "essay.txt")
    assert seg.has_text
    assert not seg.has_code
    assert all(s.segment_type == SegmentType.TEXT for s in seg.segments)


def test_txt_file_containing_code_stays_in_text_pipeline():
    # Routing is by extension: a .txt is a document even if it holds code.
    code = b"def f(x):\n    if x > 0:\n        return x\n    return 0\n"
    seg = _segment(code, "submission.txt")
    assert not seg.has_code
    assert seg.has_text
    assert "def f(x)" in seg.text_segments()[0].content


def test_direct_source_code_upload_uses_extension():
    code = b"int main(){ return 0; }"
    seg = _segment(code, "main.cpp")
    assert seg.has_code and not seg.has_text
    assert seg.code_segments()[0].language == "cpp"


def test_markdown_fenced_code_does_not_change_routing():
    md = (
        b"# Title\nSome prose explaining the approach in several words.\n\n"
        b"```python\ndef f(x):\n    return x + 1\n```\n\nMore prose after the "
        b"fence that keeps going for a while.\n"
    )
    seg = _segment(md, "notes.md")
    assert seg.has_text and not seg.has_code
    assert len(seg.segments) == 1
    # the whole document (fenced snippet included) is preserved as text
    assert "def f(x)" in seg.segments[0].content


def test_fenced_block_in_txt_does_not_change_routing():
    content = (
        b"Explanation paragraph one with enough words to be real prose text.\n\n"
        b"```java\nclass A { void f() { int x = 1; } }\n```\n"
    )
    seg = _segment(content, "notes.txt")
    assert not seg.has_code
    assert "class A" in seg.text_segments()[0].content


def test_unsupported_extension_falls_back_to_text_without_crashing():
    seg = _segment(b"some arbitrary content here", "data.xyz")
    assert seg.segments  # never crashes, never silently empty without reason
    assert seg.warnings


def test_empty_fenced_code_block_is_skipped_not_emitted():
    md = b"prose\n\n```python\n```\n\nmore prose\n"
    seg = _segment(md, "notes.md")
    assert not seg.has_code


def test_segments_all_share_parent_document_id():
    md = (
        b"prose text that is reasonably long for a paragraph of content.\n\n"
        b"```python\ndef f():\n    pass\n```\n"
    )
    seg = _segment(md, "notes.md", doc_id="submission_42")
    assert seg.segments
    assert all(s.document_id == "submission_42" for s in seg.segments)
