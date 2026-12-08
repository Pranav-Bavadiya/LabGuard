"""Plagiarism clusters for an assignment.

One rule for every submission, whether it was a single file or a ZIP:

* Every submission is one student node.
* Each pair of students has one pairwise similarity score -- the same
  number shown in the report's "Compared With / Similarity" table.
* An edge is drawn between two students when that pairwise score is
  greater than or equal to the assignment's plagiarism threshold (set by
  the professor when creating the assignment, 0-100).
* Students connected by edges are merged with a disjoint-set union (DSU);
  every resulting group with two or more students is a cluster.

A student's own overall plagiarism score plays no part in clustering.
"""

from __future__ import annotations

import logging
from collections import defaultdict

from ..repositories.assignment_repository import AssignmentRepository
from ..repositories.report_repository import ReportRepository
from ..utils.disjoint_set import DisjointSet

logger = logging.getLogger(__name__)


def pairwise_percent(similarity: float) -> float:
    """Convert a stored pairwise similarity to the percentage shown in the UI.

    Pairwise scores are stored on the 0-1 scale (``0.831`` = 83.1%); the
    report UI multiplies anything <= 1 by 100 and shows one decimal place.
    The same conversion is used here so the clustering decision is made on
    exactly the number the professor sees: a pair displayed as "70.0%" with
    a 70% threshold is clustered.
    """
    value = float(similarity)
    percent = value * 100.0 if value <= 1.0 else value
    return round(percent, 1)


class ClusteringService:
    """Generate plagiarism clusters from pairwise similarity scores."""

    def __init__(self) -> None:
        self.report_repo = ReportRepository()
        self.assignment_repo = AssignmentRepository()

    async def get_assignment_clusters(self, assignment_id: str) -> dict:
        """Get plagiarism clusters for an assignment."""
        report = await self.report_repo.get_latest_report(assignment_id)

        if not report:
            logger.info("No report to cluster | assignment_id=%s", assignment_id)
            return {
                "assignment_id": assignment_id,
                "clusters": [],
                "message": "No reports available for this assignment",
            }

        # The threshold saved with the report is the one the professor had
        # set when that detection run happened. Reports created before
        # thresholds existed fall back to the assignment's stored value,
        # then to 0.
        threshold_percent = report.get("plagiarism_threshold")
        if threshold_percent is None:
            assignment = await self.assignment_repo.get_assignment_by_id(assignment_id)
            threshold_percent = (assignment or {}).get("plagiarism_threshold", 0) or 0

        results = report.get("results", {})
        logger.debug(
            "Clustering | assignment_id=%s report_id=%s students=%d threshold=%s",
            assignment_id, report.get("id"), len(results), threshold_percent,
        )
        clusters = self._build_clusters_from_results(results, threshold_percent=threshold_percent)
        logger.info(
            "Clusters built | assignment_id=%s report_id=%s threshold=%s clusters=%d sizes=%s",
            assignment_id, report.get("id"), threshold_percent,
            len(clusters), [c["size"] for c in clusters],
        )

        return {
            "assignment_id": assignment_id,
            "clusters": clusters,
            "report_id": report["id"],
            "plagiarism_threshold": threshold_percent,
        }

    @staticmethod
    def _build_clusters_from_results(results: dict, threshold_percent: float = 0) -> list[dict]:
        """Build clusters from ``{doc_id: [doc_id, doc_group, score]}`` results.

        ``doc_group[other_id] == [passages, pairwise_similarity]``. Two
        students get an edge when their pairwise similarity, as a
        percentage, is ``>= threshold_percent``. Edges are merged with DSU
        and only groups of two or more students are returned.

        A pair with 0% similarity is never an edge (there is no evidence
        linking those students), so a threshold of 0 still does not put
        unrelated students together. A submission whose analysis failed
        (overall score ``None``) is left out, since it has no meaningful
        pairwise scores.
        """
        if not results:
            return []

        threshold_value = max(0.0, min(100.0, float(threshold_percent or 0)))

        students = [
            doc_id for doc_id, (_, _, score) in results.items() if score is not None
        ]
        if len(students) < 2:
            return []

        dsu = DisjointSet(students)
        student_set = set(students)
        edges = 0

        for doc_id in students:
            _, doc_group, _ = results[doc_id]
            for other_id, (_, similarity) in (doc_group or {}).items():
                if other_id == doc_id or other_id not in student_set or similarity is None:
                    continue
                percent = pairwise_percent(similarity)
                if percent > 0 and percent >= threshold_value:
                    dsu.union(doc_id, other_id)
                    if doc_id < other_id:
                        edges += 1

        groups: dict[str, list[str]] = defaultdict(list)
        for doc_id in students:
            groups[dsu.find(doc_id)].append(doc_id)

        clusters = [
            {"cluster_id": root, "members": sorted(members), "size": len(members)}
            for root, members in groups.items()
            if len(members) >= 2
        ]
        # Largest clusters first, then by first member, so the order is stable.
        clusters.sort(key=lambda c: (-c["size"], c["members"][0]))

        logger.debug(
            "Clustering edges | students=%d threshold=%.1f edges=%d clusters=%d",
            len(students), threshold_value, edges, len(clusters),
        )
        return clusters


__all__ = ["ClusteringService", "pairwise_percent"]
