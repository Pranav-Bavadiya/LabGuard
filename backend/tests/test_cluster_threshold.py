"""Clustering rule: one student per submission (single file or ZIP), an
edge whenever the pairwise similarity is >= the assignment's plagiarism
threshold, DSU over those edges, and only groups of two or more students
become clusters. A student's own overall score is not used.

The main fixture is a real 10-student ZIP run: two copying groups
({pdb1, pdb2, pdb3} at 72-74% pairwise, {pdb4, pdb5, pdb6} at 82-83%) with
every other pair between 36% and 64%.
"""

import asyncio
import io
import zipfile

from app.services.cluster_service import ClusteringService, pairwise_percent
from app.services.detection_service import PlagiarismConfig, PlagiarismDetector
from app.services.document_service import Document
from app.zipsubmission.zip_orchestration import ZipSubmissionInput, run_zip_aware_detection

build = ClusteringService._build_clusters_from_results

OWN_SCORES = {
    "pdb1": 78.0, "pdb2": 77.4, "pdb3": 78.1,
    "pdb4": 86.4, "pdb5": 86.5, "pdb6": 84.3,
    "pdb7": 61.9, "pdb8": 64.8, "pdb9": 62.0, "pdb10": 58.0,
}

# Pairwise similarities as shown in the report UI (percent).
PAIRS_PERCENT = {
    ("pdb1", "pdb2"): 73.5, ("pdb1", "pdb3"): 74.1, ("pdb2", "pdb3"): 72.4,
    ("pdb4", "pdb5"): 83.1, ("pdb4", "pdb6"): 82.4, ("pdb5", "pdb6"): 82.2,
    ("pdb1", "pdb4"): 63.6, ("pdb1", "pdb10"): 60.4, ("pdb1", "pdb7"): 59.9,
    ("pdb1", "pdb8"): 55.9, ("pdb1", "pdb5"): 55.9, ("pdb1", "pdb6"): 55.4,
    ("pdb1", "pdb9"): 54.5,
    ("pdb2", "pdb5"): 61.7, ("pdb2", "pdb8"): 61.0, ("pdb2", "pdb4"): 56.7,
    ("pdb2", "pdb10"): 56.3, ("pdb2", "pdb6"): 54.8, ("pdb2", "pdb7"): 54.6,
    ("pdb2", "pdb9"): 54.6,
    ("pdb3", "pdb6"): 62.3, ("pdb3", "pdb9"): 61.2, ("pdb3", "pdb4"): 56.6,
    ("pdb3", "pdb8"): 55.7, ("pdb3", "pdb5"): 55.2, ("pdb3", "pdb10"): 54.3,
    ("pdb3", "pdb7"): 54.0,
    ("pdb4", "pdb10"): 59.4, ("pdb4", "pdb7"): 58.9, ("pdb4", "pdb8"): 54.6,
    ("pdb4", "pdb9"): 53.6,
    ("pdb5", "pdb8"): 61.7, ("pdb5", "pdb7"): 53.7, ("pdb5", "pdb9"): 53.4,
    ("pdb5", "pdb10"): 36.1,
    ("pdb6", "pdb9"): 59.4, ("pdb6", "pdb8"): 53.8, ("pdb6", "pdb7"): 52.9,
    ("pdb6", "pdb10"): 36.3,
    # Not visible in the screenshots -- typical background level.
    ("pdb7", "pdb8"): 55.0, ("pdb7", "pdb9"): 55.0, ("pdb7", "pdb10"): 55.0,
    ("pdb8", "pdb9"): 55.0, ("pdb8", "pdb10"): 55.0, ("pdb9", "pdb10"): 55.0,
}

GROUP_A = ["pdb1", "pdb2", "pdb3"]
GROUP_B = ["pdb4", "pdb5", "pdb6"]


def _results(own, pairs, stored_as_fraction=True):
    """{doc_id: [doc_id, doc_group, own_score]} with bidirectional pairs,
    stored on the 0-1 scale exactly like the detection pipelines do."""
    results = {doc_id: [doc_id, {}, score] for doc_id, score in own.items()}
    for (a, b), pct in pairs.items():
        value = pct / 100.0 if stored_as_fraction else pct
        results[a][1][b] = [[], value]
        results[b][1][a] = [[], value]
    return results


def _members(clusters):
    return sorted(c["members"] for c in clusters)


# ---------------------------------------------------------------------------
# the 10-student run
# ---------------------------------------------------------------------------

def test_threshold_70_gives_the_two_real_groups_of_three():
    clusters = build(_results(OWN_SCORES, PAIRS_PERCENT), threshold_percent=70)
    assert _members(clusters) == [GROUP_A, GROUP_B]
    assert [c["size"] for c in clusters] == [3, 3]


def test_two_groups_for_every_threshold_above_strongest_cross_pair():
    # Strongest pair between the groups: pdb1-pdb4 at 63.6%. Group A stays
    # connected while its two strongest pairs (74.1%, 73.5%) are >= threshold.
    for threshold in (63.7, 64, 65, 70, 72, 73.5):
        clusters = build(_results(OWN_SCORES, PAIRS_PERCENT), threshold_percent=threshold)
        assert _members(clusters) == [GROUP_A, GROUP_B], threshold


def test_threshold_at_or_below_a_cross_pair_joins_the_groups():
    # 63.6% >= 63.6 -> pdb1-pdb4 is an edge and the groups merge.
    for threshold in (63, 63.6):
        clusters = build(_results(OWN_SCORES, PAIRS_PERCENT), threshold_percent=threshold)
        assert _members(clusters) == [sorted(GROUP_A + GROUP_B)], threshold


# ---------------------------------------------------------------------------
# the edge rule
# ---------------------------------------------------------------------------

def test_pair_equal_to_threshold_is_an_edge():
    clusters = build(_results({"a": 0.0, "b": 0.0}, {("a", "b"): 70.0}), threshold_percent=70)
    assert _members(clusters) == [["a", "b"]]


def test_pair_below_threshold_is_not_an_edge():
    clusters = build(_results({"a": 99.0, "b": 99.0}, {("a", "b"): 69.9}), threshold_percent=70)
    assert clusters == []


def test_decision_uses_the_one_decimal_value_shown_in_the_ui():
    # 0.69961 is displayed as "70.0%" -> clustered at a 70% threshold;
    # 0.69949 is displayed as "69.9%" -> not clustered.
    shown_70 = {"a": [ "a", {"b": [[], 0.69961]}, 10.0], "b": ["b", {"a": [[], 0.69961]}, 10.0]}
    shown_69_9 = {"a": ["a", {"b": [[], 0.69949]}, 10.0], "b": ["b", {"a": [[], 0.69949]}, 10.0]}
    assert _members(build(shown_70, threshold_percent=70)) == [["a", "b"]]
    assert build(shown_69_9, threshold_percent=70) == []


def test_own_scores_are_ignored():
    # Low own scores, high pairwise -> clustered.
    low_own = _results({"a": 5.0, "b": 5.0}, {("a", "b"): 90.0})
    assert _members(build(low_own, threshold_percent=70)) == [["a", "b"]]
    # High own scores, low pairwise -> not clustered.
    high_own = _results({"a": 99.0, "b": 99.0}, {("a", "b"): 20.0})
    assert build(high_own, threshold_percent=70) == []


def test_dsu_links_students_through_a_shared_neighbour():
    # a-b and b-c are edges; a-c is not, but all three end up together.
    results = _results({"a": 0, "b": 0, "c": 0},
                       {("a", "b"): 80.0, ("b", "c"): 75.0, ("a", "c"): 10.0})
    assert _members(build(results, threshold_percent=70)) == [["a", "b", "c"]]


def test_several_separate_clusters_and_singletons():
    results = _results(
        {k: 0 for k in "abcdefg"},
        {("a", "b"): 90.0, ("c", "d"): 85.0, ("d", "e"): 71.0, ("f", "g"): 40.0, ("a", "c"): 30.0},
    )
    clusters = build(results, threshold_percent=70)
    # Largest cluster first.
    assert [c["members"] for c in clusters] == [["c", "d", "e"], ["a", "b"]]


def test_edge_present_in_only_one_direction_still_counts():
    results = {"a": ["a", {"b": [[], 0.9]}, 0.0], "b": ["b", {}, 0.0]}
    assert _members(build(results, threshold_percent=70)) == [["a", "b"]]


def test_threshold_zero_joins_any_similarity_but_never_a_zero_pair():
    results = _results({"a": 0, "b": 0, "c": 0}, {("a", "b"): 0.5, ("b", "c"): 0.0})
    assert _members(build(results, threshold_percent=0)) == [["a", "b"]]


def test_threshold_100_needs_an_exact_100_percent_pair():
    results = _results({"a": 0, "b": 0, "c": 0}, {("a", "b"): 100.0, ("b", "c"): 99.9})
    assert _members(build(results, threshold_percent=100)) == [["a", "b"]]


def test_percent_scale_values_are_read_like_the_ui_reads_them():
    results = _results({"a": 0, "b": 0}, {("a", "b"): 83.1}, stored_as_fraction=False)
    assert _members(build(results, threshold_percent=70)) == [["a", "b"]]


def test_failed_analysis_is_left_out():
    results = _results({"a": 90.0, "b": 90.0}, {("a", "b"): 90.0})
    results["c"] = ["c", {"a": [[], 0.95]}, None]
    results["a"][1]["c"] = [[], 0.95]
    assert _members(build(results, threshold_percent=70)) == [["a", "b"]]


def test_pairs_to_unknown_students_are_ignored():
    results = {"a": ["a", {"ghost": [[], 0.99], "b": [[], 0.8]}, 0.0],
               "b": ["b", {"a": [[], 0.8]}, 0.0]}
    assert _members(build(results, threshold_percent=70)) == [["a", "b"]]


def test_empty_and_single_student_results():
    assert build({}, threshold_percent=70) == []
    assert build({"a": ["a", {}, 90.0]}, threshold_percent=70) == []


def test_pairwise_percent_conversion():
    assert pairwise_percent(0.831) == 83.1
    assert pairwise_percent(1.0) == 100.0
    assert pairwise_percent(83.1) == 83.1
    assert pairwise_percent(0.0) == 0.0


# ---------------------------------------------------------------------------
# ZIP and single-file submissions follow the same rule
# ---------------------------------------------------------------------------

def test_mixed_zip_and_single_file_students_use_the_same_rule():
    # Single-file reports carry passage lists in doc_group; ZIP reports carry
    # empty ones. Neither matters -- only the pairwise score does.
    results = {
        "single_x": ["single_x", {"single_y": [[{"source_start": 0}], 0.95]}, 40.0],
        "single_y": ["single_y", {"single_x": [[{"source_start": 0}], 0.95]}, 40.0],
        "zip_p": ["zip_p", {"zip_q": [[], 0.85]}, 30.0],
        "zip_q": ["zip_q", {"zip_p": [[], 0.85]}, 30.0],
        "zip_r": ["zip_r", {"zip_p": [[], 0.60]}, 90.0],
    }
    results["zip_p"][1]["zip_r"] = [[], 0.60]
    assert _members(build(results, threshold_percent=70)) == [
        ["single_x", "single_y"], ["zip_p", "zip_q"],
    ]


TEXT_SHARED = "The quick brown fox jumps over the lazy dog near the riverbank each morning. " * 8
TEXT_OTHER = "Completely unrelated independent content about astronomy and distant galaxies. " * 8


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def test_real_zip_run_clusters_the_copying_pair():
    inputs = [
        ZipSubmissionInput("sub_a", "alice", "alice.zip", _zip({"main.txt": TEXT_SHARED})),
        ZipSubmissionInput("sub_b", "bob", "bob.zip", _zip({"main.txt": TEXT_SHARED})),
        ZipSubmissionInput("sub_c", "carol", "carol.zip", _zip({"main.txt": TEXT_OTHER})),
    ]
    results, _ = run_zip_aware_detection(inputs)
    pair = pairwise_percent(results["sub_a"][1]["sub_b"][1])
    assert pair >= 70
    assert _members(build(results, threshold_percent=70)) == [["sub_a", "sub_b"]]
    # Above the pair's own score, no edge remains.
    assert build(results, threshold_percent=min(100.0, pair + 0.1)) == []


def test_real_single_file_run_clusters_the_copying_pair():
    docs = [
        Document(id="doc_a", filename="a.txt", content=TEXT_SHARED),
        Document(id="doc_b", filename="b.txt", content=TEXT_SHARED),
        Document(id="doc_c", filename="c.txt", content=TEXT_OTHER),
    ]
    results = PlagiarismDetector(PlagiarismConfig()).detect(docs)
    assert pairwise_percent(results["doc_a"][1]["doc_b"][1]) >= 70
    assert _members(build(results, threshold_percent=70)) == [["doc_a", "doc_b"]]


# ---------------------------------------------------------------------------
# service wiring
# ---------------------------------------------------------------------------

class _FakeReportRepo:
    def __init__(self, report):
        self.report = report

    async def get_latest_report(self, assignment_id):
        return self.report


class _FakeAssignmentRepo:
    def __init__(self, threshold):
        self.threshold = threshold

    async def get_assignment_by_id(self, assignment_id):
        return {"plagiarism_threshold": self.threshold}


def _service(report, assignment_threshold=0):
    svc = ClusteringService.__new__(ClusteringService)
    svc.report_repo = _FakeReportRepo(report)
    svc.assignment_repo = _FakeAssignmentRepo(assignment_threshold)
    return svc


def test_service_uses_the_threshold_saved_with_the_report():
    report = {"id": "r1", "results": _results(OWN_SCORES, PAIRS_PERCENT), "plagiarism_threshold": 70}
    out = asyncio.run(_service(report, assignment_threshold=10).get_assignment_clusters("a1"))
    assert _members(out["clusters"]) == [GROUP_A, GROUP_B]
    assert out["plagiarism_threshold"] == 70


def test_service_falls_back_to_assignment_threshold_for_old_reports():
    report = {"id": "r1", "results": _results(OWN_SCORES, PAIRS_PERCENT)}
    out = asyncio.run(_service(report, assignment_threshold=70).get_assignment_clusters("a1"))
    assert _members(out["clusters"]) == [GROUP_A, GROUP_B]


def test_service_without_report_returns_no_clusters():
    out = asyncio.run(_service(None).get_assignment_clusters("a1"))
    assert out["clusters"] == []
