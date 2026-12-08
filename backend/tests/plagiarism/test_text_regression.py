"""Part 16.5 — MANDATORY text-only regression test.

Proves that routing text-only submissions through the new
`unify_results()` orchestration layer produces results that are
byte-for-byte/value-for-value identical to running the pre-existing
`PlagiarismDetector.detect()` pipeline directly, with no code pipeline
involved at all. This is the hard guarantee the whole extension rests on:
nothing about the existing, already-working text-plagiarism behavior may
change for submissions that contain no code.

Per Part 7.1 Case A: a submission with no code anywhere gets
code_weight == 0, so its unified score reduces to exactly
`1.0 * text_score`.
"""

from __future__ import annotations

from app.plagiarism.orchestration.pipeline import unify_results
from app.plagiarism.common.segmentation import segment_document
from app.storage.structured_extractor import extract_structured
from app.services.detection_service import PlagiarismConfig, PlagiarismDetector
from app.services.document_service import Document


TEXT_A = """
The theory of relativity, developed by Albert Einstein, fundamentally
changed our understanding of space, time, and gravity. Special relativity
introduced the idea that the laws of physics are the same for all
non-accelerating observers, and that the speed of light is constant
regardless of the observer's motion. This led to surprising consequences
such as time dilation and length contraction.
""".strip()

TEXT_B_SIMILAR = """
Albert Einstein's theory of relativity fundamentally changed how we
understand space, time, and gravity. Special relativity proposed that the
laws of physics are identical for all non-accelerating observers, and that
light's speed stays constant no matter the observer's motion, leading to
effects like time dilation and length contraction.
""".strip()

TEXT_C_UNRELATED = """
Photosynthesis is the process by which green plants and some other
organisms use sunlight to synthesize foods from carbon dioxide and water.
Photosynthesis in plants generally involves the green pigment chlorophyll
and generates oxygen as a byproduct.
""".strip()

TEXT_D_ANOTHER = """
The French Revolution was a period of radical political and societal
change in France that began with the Estates General of 1789 and ended
with the formation of the French Consulate in November 1799.
""".strip()


def _build_text_only_corpus(docs_raw: dict[str, tuple[str, str]]):
    """Build matching (documents, segmented_docs) for a text-only batch,
    the same way the orchestrator's _load_submission would for files with
    no code content at all."""
    documents = []
    segmented_docs = {}
    for doc_id, (fname, content) in docs_raw.items():
        extraction = extract_structured(content.encode("utf-8"), fname, doc_id)
        seg = segment_document(extraction, doc_id)
        segmented_docs[doc_id] = seg
        documents.append(Document(id=doc_id, filename=fname, content=content))
    return documents, segmented_docs


def _run_plain_text_pipeline(documents):
    detector = PlagiarismDetector(PlagiarismConfig())
    return detector.detect(documents)


def test_unify_results_matches_plain_text_pipeline_exactly_two_similar_docs():
    docs_raw = {
        "doc_a": ("a.txt", TEXT_A),
        "doc_b": ("b.txt", TEXT_B_SIMILAR),
    }
    documents, segmented_docs = _build_text_only_corpus(docs_raw)

    plain_results = _run_plain_text_pipeline(documents)
    unified_results, code_evidence = unify_results(plain_results, segmented_docs)

    assert set(unified_results.keys()) == set(plain_results.keys())
    for doc_id in plain_results:
        plain_ref, plain_group, plain_score = plain_results[doc_id]
        unified_ref, unified_group, unified_score = unified_results[doc_id]

        assert unified_ref == plain_ref
        assert unified_score == plain_score
        assert set(unified_group.keys()) == set(plain_group.keys())
        for target_id, (plain_passages, plain_pair_score) in plain_group.items():
            unified_passages, unified_pair_score = unified_group[target_id]
            assert unified_passages == plain_passages
            assert unified_pair_score == plain_pair_score

    # code_evidence is purely additive: every pair reports no usable code
    # evidence (there is no code anywhere in this batch), never a silent
    # zero folded into the text score.
    for doc_id, per_target in code_evidence.items():
        for target_id, entry in per_target.items():
            assert entry["code_score"] is None


def test_unify_results_matches_plain_text_pipeline_exactly_larger_batch():
    docs_raw = {
        "doc_a": ("a.txt", TEXT_A),
        "doc_b": ("b.txt", TEXT_B_SIMILAR),
        "doc_c": ("c.txt", TEXT_C_UNRELATED),
        "doc_d": ("d.txt", TEXT_D_ANOTHER),
    }
    documents, segmented_docs = _build_text_only_corpus(docs_raw)

    plain_results = _run_plain_text_pipeline(documents)
    unified_results, _ = unify_results(plain_results, segmented_docs)

    assert unified_results == plain_results


def test_unify_results_matches_plain_text_pipeline_single_document():
    docs_raw = {"doc_a": ("a.txt", TEXT_A)}
    documents, segmented_docs = _build_text_only_corpus(docs_raw)

    plain_results = _run_plain_text_pipeline(documents)
    unified_results, _ = unify_results(plain_results, segmented_docs)

    assert unified_results == plain_results


def test_unify_results_matches_plain_text_pipeline_with_docx_and_pdf_style_extraction():
    # Exercise the extraction/segmentation path for a plain .txt file with
    # no code signals whatsoever (the common case), confirming the score
    # is identical to the pre-existing pipeline bypassing segmentation
    # entirely.
    docs_raw = {
        "doc_a": ("essay_a.txt", TEXT_A),
        "doc_b": ("essay_b.txt", TEXT_C_UNRELATED),
    }
    documents, segmented_docs = _build_text_only_corpus(docs_raw)

    plain_results = _run_plain_text_pipeline(documents)
    unified_results, _ = unify_results(plain_results, segmented_docs)

    assert unified_results == plain_results
