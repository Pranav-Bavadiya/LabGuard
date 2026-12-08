"""Part 16 — cross-student grouping and Part 8 weighted-aggregation tests:
extension grouping, same-student exclusion, multiple files of the same
extension per student (no double-counting), and the exact weighted-average
formula including equal/different sizes, unsupported/failed/empty files,
and the "no analyzable files" insufficient case."""

import pytest

from app.zipsubmission.grouping import (
    FileAnalysisStatus,
    FileScore,
    SubmissionFile,
    aggregate_pairwise_file_scores_to_submission_pair,
    aggregate_submission_zip_score,
    eligible_cross_student_pairs,
    group_files_by_extension,
    group_files_by_filename,
    weighted_zip_score,
)


def _file(sub_id, student_id, path, size=100, ext=None):
    extension = ext if ext is not None else ("." + path.rsplit(".", 1)[-1] if "." in path else "")
    return SubmissionFile(
        submission_id=sub_id, student_id=student_id, relative_path=path,
        extension=extension, size_bytes=size,
    )


def test_group_files_by_extension_groups_across_students():
    files = [
        _file("s1", "alice", "main.py"),
        _file("s2", "bob", "main.py"),
        _file("s1", "alice", "notes.txt"),
    ]
    groups = group_files_by_extension(files)
    assert set(groups.keys()) == {".py", ".txt"}
    assert len(groups[".py"]) == 2
    assert len(groups[".txt"]) == 1


def test_extension_grouping_is_case_insensitive():
    files = [_file("s1", "alice", "Main.PY"), _file("s2", "bob", "other.py")]
    groups = group_files_by_extension(files)
    assert set(groups.keys()) == {".py"}
    assert len(groups[".py"]) == 2


def test_same_student_files_are_never_paired():
    files = [
        _file("s1", "alice", "a.py"),
        _file("s1", "alice", "b.py"),  # same submission, same extension
    ]
    pairs = eligible_cross_student_pairs(files)
    assert pairs == []


def test_cross_student_pairs_are_formed():
    files = [_file("s1", "alice", "a.py"), _file("s2", "bob", "a.py")]
    pairs = eligible_cross_student_pairs(files)
    assert len(pairs) == 1
    a, b = pairs[0]
    assert {a.submission_id, b.submission_id} == {"s1", "s2"}


def test_multiple_same_name_files_per_student_no_double_counting():
    # Alice and Bob each have a.py and b.py -- only a<->a and b<->b are
    # eligible (strict one-to-one), each exactly once, never same-student.
    files = [
        _file("s1", "alice", "a.py"),
        _file("s1", "alice", "b.py"),
        _file("s2", "bob", "a.py"),
        _file("s2", "bob", "b.py"),
    ]
    pairs = eligible_cross_student_pairs(files)
    assert len(pairs) == 2  # a-a, b-b
    for a, b in pairs:
        assert a.submission_id != b.submission_id
        assert a.relative_path.lower() == b.relative_path.lower()
    seen = set()
    for a, b in pairs:
        key = tuple(sorted((f"{a.submission_id}:{a.relative_path}", f"{b.submission_id}:{b.relative_path}")))
        assert key not in seen
        seen.add(key)


def test_different_filenames_same_extension_are_not_paired():
    files = [
        _file("s1", "alice", "task1.py"),
        _file("s2", "bob", "task2.py"),
        _file("s3", "carol", "solution.py"),
    ]
    assert eligible_cross_student_pairs(files) == []


def test_same_filename_different_extension_is_not_paired():
    files = [_file("s1", "alice", "task1.py"), _file("s2", "bob", "task1.txt")]
    assert eligible_cross_student_pairs(files) == []


def test_filename_and_extension_match_is_case_insensitive():
    files = [_file("s1", "alice", "Task1.PY"), _file("s2", "bob", "task1.py")]
    pairs = eligible_cross_student_pairs(files)
    assert len(pairs) == 1


def test_folder_paths_are_ignored_when_matching():
    files = [
        _file("s1", "alice", "src/lab/task1.py"),
        _file("s2", "bob", "task1.py"),
        _file("s3", "carol", "other\\task1.py"),
    ]
    pairs = eligible_cross_student_pairs(files)
    assert len(pairs) == 3  # s1-s2, s1-s3, s2-s3


def test_group_files_by_filename_groups_only_identical_names():
    files = [
        _file("s1", "alice", "task1.py"),
        _file("s2", "bob", "dir/TASK1.py"),
        _file("s1", "alice", "task2.py"),
        _file("s2", "bob", "task1.txt"),
    ]
    groups = group_files_by_filename(files)
    assert set(groups.keys()) == {"task1.py", "task2.py", "task1.txt"}
    assert len(groups["task1.py"]) == 2


def test_weighted_zip_score_equal_sizes_is_plain_average():
    fs = [
        FileScore(_file("s1", "a", "a.py", size=100), score=1.0, status=FileAnalysisStatus.ANALYZED),
        FileScore(_file("s1", "a", "b.py", size=100), score=0.0, status=FileAnalysisStatus.ANALYZED),
    ]
    score, status = weighted_zip_score(fs)
    assert score == 0.5
    assert status == "ok"


def test_weighted_zip_score_different_sizes_weights_larger_file_more():
    fs = [
        FileScore(_file("s1", "a", "big.py", size=900), score=1.0, status=FileAnalysisStatus.ANALYZED),
        FileScore(_file("s1", "a", "small.py", size=100), score=0.0, status=FileAnalysisStatus.ANALYZED),
    ]
    score, status = weighted_zip_score(fs)
    assert score == 0.9
    assert status == "ok"


def test_weighted_zip_score_excludes_failed_and_unsupported_never_zero():
    fs = [
        FileScore(_file("s1", "a", "ok.py", size=100), score=0.8, status=FileAnalysisStatus.ANALYZED),
        FileScore(_file("s1", "a", "broken.bin", size=5000), score=None, status=FileAnalysisStatus.FAILED),
        FileScore(_file("s1", "a", "weird.xyz", size=5000), score=None, status=FileAnalysisStatus.UNSUPPORTED),
    ]
    score, status = weighted_zip_score(fs)
    # Only the analyzed file contributes -- the huge failed/unsupported
    # files must NOT drag the score toward zero.
    assert score == 0.8
    assert status == "partial"


def test_weighted_zip_score_no_analyzable_files_is_insufficient_not_zero():
    fs = [
        FileScore(_file("s1", "a", "broken.bin", size=100), score=None, status=FileAnalysisStatus.FAILED),
        FileScore(_file("s1", "a", "empty.txt", size=0), score=None, status=FileAnalysisStatus.EMPTY),
    ]
    score, status = weighted_zip_score(fs)
    assert score is None
    assert status == "insufficient"


def test_aggregate_submission_zip_score_preserves_per_file_breakdown():
    fs = [
        FileScore(_file("s1", "a", "a.py", size=50), score=0.4, status=FileAnalysisStatus.ANALYZED),
    ]
    agg = aggregate_submission_zip_score("s1", fs)
    assert agg.submission_id == "s1"
    assert agg.score == 0.4
    assert agg.status == "ok"
    breakdown = agg.per_file_breakdown
    assert breakdown == [
        {"relative_path": "a.py", "extension": ".py", "size_bytes": 50, "score": 0.4, "status": "analyzed"}
    ]


def test_aggregate_pairwise_file_scores_uses_size_weighted_average_not_max():
    # Equal-sized file-pairs -> plain average, NOT the max (0.9).
    triples = [(100, 100, 0.2), (100, 100, 0.9)]
    result = aggregate_pairwise_file_scores_to_submission_pair(triples)
    assert result == pytest.approx(0.55)


def test_aggregate_pairwise_file_scores_weights_larger_file_pairs_more():
    # A big, heavily-copied file-pair should dominate a small, unrelated one,
    # but the result must stay a weighted average, never collapse to the max.
    triples = [(10, 10, 0.1), (990, 990, 0.9)]
    result = aggregate_pairwise_file_scores_to_submission_pair(triples)
    expected = (20 * 0.1 + 1980 * 0.9) / (20 + 1980)
    assert result == pytest.approx(expected)
    assert result < 0.9


def test_aggregate_pairwise_file_scores_ignores_zero_size_pairs():
    triples = [(0, 0, 0.99), (100, 100, 0.3)]
    result = aggregate_pairwise_file_scores_to_submission_pair(triples)
    assert result == pytest.approx(0.3)


def test_aggregate_pairwise_file_scores_empty_returns_none():
    assert aggregate_pairwise_file_scores_to_submission_pair([]) is None


def test_aggregate_pairwise_file_scores_all_zero_size_returns_none():
    assert aggregate_pairwise_file_scores_to_submission_pair([(0, 0, 0.5)]) is None
