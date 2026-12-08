"""Part 16 — ZIP-aware orchestration end-to-end tests.

Exercises ``run_zip_aware_detection`` directly (pure, no DB) with
synthetic ZIP submissions covering: two near-identical submissions vs. one
independent one, same-student files never compared, and the merged
results shape being directly usable by the rest of the app (0-100 overall
score scale, consistent with the normal single-file pipeline)."""

import io
import zipfile

from app.services.detection_service import PlagiarismConfig
from app.zipsubmission.zip_orchestration import ZipSubmissionInput, run_zip_aware_detection

TEXT_A = (
    "The quick brown fox jumps over the lazy dog near the riverbank each morning. "
) * 8
TEXT_B = TEXT_A  # near-identical to A
TEXT_C = (
    "Completely unrelated independent content about astronomy and distant galaxies. "
) * 8


def make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _inputs():
    return [
        ZipSubmissionInput(
            submission_id="sub_a", student_id="alice", zip_filename="alice.zip",
            zip_content=make_zip({"main.txt": TEXT_A.encode()}),
        ),
        ZipSubmissionInput(
            submission_id="sub_b", student_id="bob", zip_filename="bob.zip",
            zip_content=make_zip({"main.txt": TEXT_B.encode()}),
        ),
        ZipSubmissionInput(
            submission_id="sub_c", student_id="carol", zip_filename="carol.zip",
            zip_content=make_zip({"main.txt": TEXT_C.encode()}),
        ),
    ]


def test_results_shape_matches_normal_pipeline_contract():
    results, zip_aggregation = run_zip_aware_detection(_inputs())

    assert set(results.keys()) == {"sub_a", "sub_b", "sub_c"}
    for doc_id, entry in results.items():
        assert len(entry) == 3
        assert entry[0] == doc_id
        assert isinstance(entry[1], dict)  # doc_group
        assert isinstance(entry[2], (int, float))  # overall score


def test_overall_scores_are_on_the_0_to_100_scale():
    # Not the 0-1 fraction scale -- must match the normal pipeline's
    # overall-score convention so merged results are directly comparable.
    results, _ = run_zip_aware_detection(_inputs())
    for _, _, score in results.values():
        assert 0.0 <= score <= 100.0


def test_near_identical_submissions_score_much_higher_than_independent_one():
    results, _ = run_zip_aware_detection(_inputs())
    score_a = results["sub_a"][2]
    score_b = results["sub_b"][2]
    score_c = results["sub_c"][2]

    assert score_a > 50.0
    assert score_b > 50.0
    assert score_c < score_a
    assert score_c < score_b


def test_zip_aggregation_score_matches_merged_results_score():
    results, zip_aggregation = run_zip_aware_detection(_inputs())
    for submission_id, (_, _, overall_score) in results.items():
        assert zip_aggregation[submission_id]["score"] == overall_score


def test_configurable_code_weights_are_accepted_without_error():
    results, _ = run_zip_aware_detection(
        _inputs(), ast_weight=0.8, token_weight=0.2,
        text_config=PlagiarismConfig(),
    )
    assert len(results) == 3


def test_same_student_multiple_files_are_never_compared_to_each_other():
    # Give alice two files of the same extension; they must never be
    # compared against each other, only against other students' files.
    inputs = [
        ZipSubmissionInput(
            submission_id="sub_a", student_id="alice", zip_filename="alice.zip",
            zip_content=make_zip({"a.txt": TEXT_A.encode(), "b.txt": TEXT_A.encode()}),
        ),
        ZipSubmissionInput(
            submission_id="sub_b", student_id="bob", zip_filename="bob.zip",
            zip_content=make_zip({"c.txt": TEXT_C.encode()}),
        ),
    ]
    # Should not raise, and alice's own two identical files must not
    # inflate her own score via a same-student self-comparison.
    results, zip_aggregation = run_zip_aware_detection(inputs)
    assert "sub_a" in results and "sub_b" in results


def test_mixed_zip_content_some_files_unsupported_does_not_abort_submission():
    inputs = [
        ZipSubmissionInput(
            submission_id="sub_a", student_id="alice", zip_filename="alice.zip",
            zip_content=make_zip({
                "main.txt": TEXT_A.encode(),
                "binary.dat": bytes(range(256)) * 4,
            }),
        ),
        ZipSubmissionInput(
            submission_id="sub_b", student_id="bob", zip_filename="bob.zip",
            zip_content=make_zip({"main.txt": TEXT_B.encode()}),
        ),
    ]
    results, zip_aggregation = run_zip_aware_detection(inputs)
    # The submission as a whole must still produce a result even though
    # one of its files may be unsupported/binary.
    assert "sub_a" in results
    assert zip_aggregation["sub_a"]["status"] in {"ok", "partial", "insufficient"}


def test_empty_batch_returns_empty_results():
    results, zip_aggregation = run_zip_aware_detection([])
    assert results == {}
    assert zip_aggregation == {}


def test_files_with_different_names_are_never_compared():
    # Identical content, but different filenames -> no cross-student
    # comparison at all, so neither submission picks up a match.
    inputs = [
        ZipSubmissionInput(
            submission_id="sub_a", student_id="alice", zip_filename="alice.zip",
            zip_content=make_zip({"task1.txt": TEXT_A.encode()}),
        ),
        ZipSubmissionInput(
            submission_id="sub_b", student_id="bob", zip_filename="bob.zip",
            zip_content=make_zip({"task2.txt": TEXT_A.encode()}),
        ),
    ]
    results, _ = run_zip_aware_detection(inputs)
    assert results["sub_a"][1] == {}
    assert results["sub_b"][1] == {}
    assert results["sub_a"][2] == 0.0
    assert results["sub_b"][2] == 0.0


def test_same_filename_in_different_folders_and_case_is_compared():
    inputs = [
        ZipSubmissionInput(
            submission_id="sub_a", student_id="alice", zip_filename="alice.zip",
            zip_content=make_zip({"src/Task1.TXT": TEXT_A.encode()}),
        ),
        ZipSubmissionInput(
            submission_id="sub_b", student_id="bob", zip_filename="bob.zip",
            zip_content=make_zip({"task1.txt": TEXT_A.encode()}),
        ),
    ]
    results, _ = run_zip_aware_detection(inputs)
    assert "sub_b" in results["sub_a"][1]
    assert results["sub_a"][2] > 50.0


def test_pairwise_submission_score_is_size_weighted_not_max_of_one_file():
    # Two students share one small, fully-copied file ("report.txt") but
    # each also has a large, unrelated second file ("notes.md"). The old
    # max-of-file-pairs behavior would report this submission pair as
    # near-100% similar on the strength of the tiny copied file alone, the
    # same mismatch the professor ran into: a single matching file pushing
    # the pairwise number far above what either submission's own,
    # size-weighted overall score shows. Weighting by file size instead
    # means the large, unrelated file should pull the pairwise score down
    # close to zero.
    shared_small = "The exact same short report text. " * 2  # ~100 bytes, identical
    unique_large_a = (
        "Alice's completely unrelated essay about coral reef ecosystems and tidal patterns. "
    ) * 40  # a few KB
    unique_large_b = (
        "Bob's completely unrelated essay about volcanic geology and tectonic plate drift. "
    ) * 40  # a few KB, unrelated to Alice's

    inputs = [
        ZipSubmissionInput(
            submission_id="sub_a", student_id="alice", zip_filename="alice.zip",
            zip_content=make_zip({
                "report.txt": shared_small.encode(),
                "notes.md": unique_large_a.encode(),
            }),
        ),
        ZipSubmissionInput(
            submission_id="sub_b", student_id="bob", zip_filename="bob.zip",
            zip_content=make_zip({
                "report.txt": shared_small.encode(),
                "notes.md": unique_large_b.encode(),
            }),
        ),
    ]
    results, _ = run_zip_aware_detection(inputs)

    pair_score = results["sub_a"][1]["sub_b"][1]
    # report.txt alone matches almost exactly (~1.0), but it is a small
    # fraction of the combined bytes compared between these two students,
    # so the size-weighted pairwise score must land well below that,
    # nowhere near the old max-based ~1.0 result.
    assert pair_score < 0.3

    # The submission's own overall score and its pairwise score against
    # its one real match are now computed the same way (size-weighted),
    # so they should no longer be wildly inconsistent with each other.
    own_score_fraction = results["sub_a"][2] / 100.0
    assert abs(own_score_fraction - pair_score) < 0.2
