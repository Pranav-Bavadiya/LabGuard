"""Part 16 — end-to-end integration test for
``DetectionOrchestrationService._process_detection_job`` covering the
full new feature set together: a mix of normal and ZIP submissions,
professor-configured text/code weights, an assignment plagiarism
threshold, and token-based progress-info persistence. All repository/
service boundaries are mocked -- no real MongoDB is touched -- so this
runs the actual orchestration code path end-to-end without infrastructure.

Uses ``asyncio.run`` directly (rather than ``pytest.mark.asyncio``) so no
new test dependency needs to be added to the project.
"""

import asyncio
import io
import zipfile
from unittest.mock import AsyncMock

import pytest

from app.services.detection_orchestration_service import DetectionOrchestrationService

TEXT_A = "The quick brown fox jumps over the lazy dog near the riverbank each morning. " * 6
TEXT_B = TEXT_A  # near-identical to A
TEXT_C = "Completely unrelated independent content about astronomy and distant galaxies. " * 6


def make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


@pytest.fixture
def wired_service():
    svc = DetectionOrchestrationService()

    submissions = [
        {"id": "s1", "document_id": "doc_a", "student_id": "alice"},
        {"id": "s2", "document_id": "doc_b", "student_id": "bob"},
        {"id": "s3", "document_id": "doc_zip_c", "student_id": "carol"},
    ]
    binary_by_doc = {
        "doc_a": TEXT_A.encode("utf-8"),
        "doc_b": TEXT_B.encode("utf-8"),
        "doc_zip_c": make_zip({"main.txt": TEXT_C.encode("utf-8")}),
    }
    metadata_by_doc = {
        "doc_a": {"filename": "alice.txt"},
        "doc_b": {"filename": "bob.txt"},
        "doc_zip_c": {"filename": "carol_submission.zip"},
    }

    async def fake_get_document(document_id):
        return metadata_by_doc.get(document_id)

    async def fake_get_binary(document_id):
        return binary_by_doc.get(document_id)

    async def fake_get_content(document_id):
        return binary_by_doc[document_id].decode("utf-8")

    svc.submission_repo.list_assignment_submissions = AsyncMock(return_value=submissions)
    svc.document_service.get_document = fake_get_document
    svc.document_service.get_document_binary_content = fake_get_binary
    svc.document_service.get_document_content = fake_get_content

    svc.assignment_repo.get_assignment_by_id = AsyncMock(
        return_value={"assignment_id": "a1", "plagiarism_threshold": 10}
    )

    svc._created_reports = []

    async def fake_create_report(**kwargs):
        svc._created_reports.append(kwargs)
        return {
            "report_id": "r1",
            "average_similarity": kwargs["average_similarity"],
            "max_similarity": kwargs["max_similarity"],
        }

    svc.report_repo.create_report = fake_create_report

    svc._progress_calls = []

    async def fake_set_progress(job_id, **kwargs):
        svc._progress_calls.append(kwargs)
        return True

    svc.detection_repo.set_job_progress_info = fake_set_progress
    svc.detection_repo.update_detection_job = AsyncMock(return_value=True)

    return svc


def test_process_job_handles_mixed_normal_and_zip_submissions(wired_service):
    svc = wired_service
    result = asyncio.run(
        svc._process_detection_job(
            "job1", "a1",
            text_weights={"gst_coverage": 40, "pos_similarity": 40, "style_divergence": 20},
            code_weights={"ast_score": 70, "token_score": 30},
        )
    )

    assert result["status"] == "completed"
    report = svc._created_reports[0]
    assert set(report["results"].keys()) == {"doc_a", "doc_b", "doc_zip_c"}


def test_applied_weights_and_threshold_are_persisted_on_the_report(wired_service):
    svc = wired_service
    text_weights = {"gst_coverage": 40, "pos_similarity": 40, "style_divergence": 20}
    code_weights = {"ast_score": 70, "token_score": 30}

    asyncio.run(
        svc._process_detection_job(
            "job1", "a1", text_weights=text_weights, code_weights=code_weights
        )
    )

    report = svc._created_reports[0]
    assert report["applied_weights"] == {"text_weights": text_weights, "code_weights": code_weights}
    assert report["plagiarism_threshold"] == 10


def test_zip_aggregation_is_persisted_on_the_report(wired_service):
    svc = wired_service
    asyncio.run(svc._process_detection_job("job1", "a1"))

    report = svc._created_reports[0]
    assert "doc_zip_c" in report["zip_aggregation"]
    assert report["zip_aggregation"]["doc_zip_c"]["status"] in {"ok", "partial", "insufficient"}


def test_token_progress_info_is_persisted_before_processing(wired_service):
    svc = wired_service
    asyncio.run(svc._process_detection_job("job1", "a1"))

    stages = [c.get("stage") for c in svc._progress_calls if "stage" in c]
    assert stages == ["loading", "processing", "completed"]

    processing_call = next(c for c in svc._progress_calls if c.get("stage") == "processing")
    assert processing_call["total_tokens"] > 0
    assert processing_call["estimated_seconds"] > 0


def test_default_weights_are_used_when_none_provided(wired_service):
    svc = wired_service
    result = asyncio.run(svc._process_detection_job("job1", "a1"))
    assert result["status"] == "completed"
    report = svc._created_reports[0]
    assert report["applied_weights"] == {"text_weights": None, "code_weights": None}


def test_fingerprint_changes_when_weights_change(wired_service):
    submissions = asyncio.run(wired_service.submission_repo.list_assignment_submissions("a1"))
    fp_default = wired_service._fingerprint(submissions)
    fp_custom = wired_service._fingerprint(
        submissions,
        text_weights={"gst_coverage": 10, "pos_similarity": 10, "style_divergence": 80},
    )
    assert fp_default != fp_custom


def test_overall_scores_in_merged_results_stay_on_0_to_100_scale(wired_service):
    svc = wired_service
    asyncio.run(svc._process_detection_job("job1", "a1"))

    report = svc._created_reports[0]
    for doc_id, (_, _, score) in report["results"].items():
        assert 0.0 <= score <= 100.0, f"{doc_id} score {score} not on 0-100 scale"
