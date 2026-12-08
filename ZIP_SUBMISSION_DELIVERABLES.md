# LabGuard — ZIP Submissions, Configurable Weights, Threshold & Progress (Part 19)

This document covers the second extension phase: ZIP submission support,
configurable detection weights, assignment-level plagiarism threshold, and
token-based progress estimation. It builds on top of the first phase
(AST + token fingerprinting source-code plagiarism detection) and does not
modify that phase's behavior for non-ZIP, default-weight submissions.

## 1. Architecture summary

```
                ┌──────────────────────────────────────────────┐
                │        DetectionOrchestrationService          │
                │           (_process_detection_job)             │
                └───────────────┬────────────────┬──────────────┘
                                 │                │
                     looks_like_zip() partitions submissions
                                 │                │
                   ┌─────────────▼───┐   ┌────────▼─────────────┐
                   │ normal (1 file)  │   │ ZIP submissions       │
                   │  pipeline        │   │  (zipsubmission/*)    │
                   │  (UNCHANGED)     │   │                       │
                   └─────────────┬───┘   └────────┬─────────────┘
                                 │                │
                         unify_results()   run_zip_aware_detection()
                     (ast_weight/token_weight)  (same weights,
                                 │             separate module)
                                 └────────┬───────┘
                                          ▼
                              merged {doc_id: [doc_id, doc_group, score]}
                                          │
                              applied_weights / plagiarism_threshold /
                                 zip_aggregation → ReportRepository
```

Key design decision: **ZIP handling is a completely separate module**
(`app/zipsubmission/`) that is never imported by the text/code pipelines
themselves. The orchestration service is the only place that decides
whether a submission is a ZIP (by magic bytes, never by filename) and
routes it to one path or the other. This satisfies the spec's explicit
"do not mix ZIP extraction logic into the existing text or code plagiarism
detection modules" requirement and keeps the non-ZIP code path provably
unchanged.

## 2. Files created

| File | Purpose |
|---|---|
| `backend/app/zipsubmission/zip_extractor.py` | Secure ZIP extraction: magic-byte detection, Zip Slip prevention, zip-bomb guards (ratio + total size + file count + per-file size), encrypted/corrupted-archive handling, duplicate-entry handling, explicit non-recursive nested-ZIP policy. |
| `backend/app/zipsubmission/grouping.py` | Pure cross-student file grouping by extension, same-submission exclusion, and the Part 8 file-size-weighted ZIP-level aggregation formula. No I/O, no MongoDB — fully unit-testable in isolation. |
| `backend/app/zipsubmission/zip_orchestration.py` | Wires extraction + grouping + the **existing** text/code pipelines into one ZIP-aware detection pass, returning results in the exact same shape the rest of the app expects. |
| `backend/app/services/progress_estimation_service.py` | Token-based time estimation: `EstimatedSeconds = (TotalTokens/1000) × 30`, reusing the existing text and code tokenizers. |
| `backend/app/db/schemas/weights_schema.py` | Pydantic `TextWeights`/`CodeWeights` models with sum-to-100 validation and percentage→fraction conversion. |
| `backend/tests/zipsubmission/*`, `backend/tests/test_weights_schema.py`, `backend/tests/test_progress_estimation.py`, `backend/tests/test_cluster_threshold.py`, `backend/tests/test_detection_orchestration_zip_weights.py` | New Part 16 test suite (69 new tests). |

## 3. Files modified

- `app/plagiarism/orchestration/pipeline.py` — `CodePipelineRunner`/`unify_results` accept `ast_weight`/`token_weight` (default 0.5/0.5, unchanged for any caller that omits them).
- `app/services/detection_service.py` — `PlagiarismConfig` gained `gst_weight`/`pos_weight`/`style_weight` fields (defaults match the prior hardcoded values exactly); `_compute_doc_similarity` reads them instead of hardcoded constants.
- `app/repositories/report_repository.py` — `create_report()` accepts and stores `applied_weights`, `plagiarism_threshold`, `zip_aggregation` (all optional/additive).
- `app/db/schemas/assignment_schema.py`, `app/repositories/assignment_repository.py`, `app/services/assignment_service.py`, `app/api/v1/assignments.py` — threaded a new `plagiarism_threshold: int` (0–100, default 0) field end-to-end from the create-assignment form to the database.
- `app/services/cluster_service.py` — clusters are built from pairwise scores against the assignment's threshold (see section 6; this replaced the original own-score filter).
- `app/repositories/detection_repository.py` — `create_detection_job` accepts `text_weights`/`code_weights`; new `set_job_progress_info()` method persists `total_tokens`, `estimated_seconds`, `stage`, `started_at` on the job document.
- `app/services/detection_orchestration_service.py` — the core rewiring: partitions submissions into ZIP/normal, runs both paths with the same configured weights, merges results, computes/persists token-based progress info, resolves the assignment's threshold, and persists everything on the report. `_fingerprint()` now folds weights into the cache key so a re-run with different weights never reuses a stale report.
- `app/api/v1/detection.py` — `DetectionRunRequest` accepts optional `text_weights`/`code_weights`, validated via the Pydantic models above and threaded into `start_detection`.
- Frontend: `create-assignment-form.tsx` (threshold slider), `features/teacher/api.ts` (new types/fields), the teacher submissions page (weight sliders before running detection), `detection-progress.tsx` (0%→90%→100% progress bar).

## 4. ZIP extraction, grouping & aggregation

- **Detection**: `looks_like_zip()` checks the first bytes (`PK\x03\x04` etc.), never the filename.
- **Safety limits** (all overridable): 500 files max, 200 MB total uncompressed, 25 MB per file, 100× max per-entry compression ratio. Exceeding total size or file count raises `ZipValidationError` (archive-level failure); a single bad entry (unsafe path, oversized, suspicious ratio, encrypted, duplicate) is recorded in `result.skipped` and the rest of the archive still processes (Part 15).
- **Zip Slip**: every entry path is normalized with `posixpath.normpath` and rejected if it starts with `/`, contains a Windows drive letter, or resolves above the archive root.
- **Nested ZIPs**: explicitly **not** recursed into — a `.zip` entry inside a ZIP is reported as `SKIPPED_NESTED_ARCHIVE` and left alone. This is a deliberate, documented policy choice rather than an oversight.
- **Grouping**: `group_files_by_extension()` buckets files (lower-cased extension) across every student's ZIP; `eligible_cross_student_pairs()` only pairs files from *different* submissions, with exact deduplication so two files are never compared twice however many files either student has of that extension.
- **Aggregation (Part 8 formula)**:

  ```
  ZIPScore = Σ(FileSize_i × FileScore_i) / Σ(FileSize_i)
  ```

  using **original uncompressed** file sizes. Unsupported/failed/empty files are excluded from both the numerator and denominator — never counted as a zero score. If no file in a submission is analyzable, the ZIP score is `None` with status `"insufficient"` (never `0.0`).

## 5. Configurable weights

- `TextWeights` (GST/POS/Style, default 50/30/20) and `CodeWeights` (AST/Token, default 60/40) are Pydantic models requiring each group to sum to exactly 100 — validated on the API request (`422` on failure) and implicitly again by the dataclass defaults if omitted.
- Weights are converted to fractions and passed straight into the **existing** `PlagiarismConfig`/`combine_code_evidence`/`unify_results` machinery — no parallel detection logic was written.
- Weights are **execution-scoped only**: they are never written back as a stored default anywhere, and are persisted on the job document (`text_weights`/`code_weights`) purely so the background task — which only receives `job_id`/`assignment_id` — can read them back.
- `applied_weights` is stored on every report, so re-opening an old report always shows the weights that actually produced it, even if a later run used different ones.
- The detection-cache fingerprint now folds weights into its hash, so a re-run with different weights never silently reuses a stale cached report.

## 6. Assignment-level plagiarism threshold

- A 0–100 slider on assignment creation (default 0), stored on the assignment and also snapshotted per-report once a detection run happens.
- **Clustering rule (current):** every submission, single file or ZIP, is one student. Two students get an edge when their pairwise similarity (the value shown in the report's "Compared With / Similarity" table, one decimal place) is **greater than or equal to** the threshold. Edges are merged with union-find (DSU) and every group of two or more students is a cluster. A student's own overall score is not used. A 0% pair is never an edge, and a failed analysis (`score is None`) is left out.
- This replaced the original rule, which only let students whose own overall score was strictly above the threshold into clustering and then joined them at a fixed 50% pairwise floor. That chained unrelated ZIP submissions together (same-task code files score 50–64% against each other) and could leave a genuinely copying pair out when their size-averaged own scores fell below the threshold.
- Every student keeps their own report and score either way; clustering never deletes or recomputes anything.

### Correctness fixes made during this phase (found via the new test suite)

Two scale-consistency bugs were caught and fixed while writing the formal
Part 16 tests, both of which the ad-hoc manual verification script from
earlier in this phase had not exercised:

1. **ZIP submission overall score was on a 0–1 fraction scale** while every
   other overall document score in the app is on a 0–100 scale (see
   `detection_service`'s "Convert to percentage" step and `unify_results`'s
   `[0, 100]` clamp). Fixed in `zip_orchestration.py` by scaling the Part 8
   weighted average up by ×100 before it enters the merged results dict.
2. **The cluster-threshold eligibility check divided the threshold by 100**
   and compared it against the (0–100-scale) score, which made the
   threshold almost never exclude anyone in practice. Fixed in
   `cluster_service.py` by comparing both values directly on the 0–100
   scale.

Both are covered by regression tests (`test_detection_orchestration_zip_weights.py::test_overall_scores_in_merged_results_stay_on_0_to_100_scale`, `test_cluster_threshold.py::test_threshold_boundary_equality_is_excluded_strictly_greater_than`, etc.) so they cannot silently regress.

## 7. Token-based progress bar

- Backend: counts tokens across every eligible text `Document` and code `Segment` (reusing the existing text/code tokenizers, never introducing a new tokenizer), computes `EstimatedSeconds = ceil(max(5, (TotalTokens/1000) × 30))`, and persists `total_tokens`/`estimated_seconds`/`stage`/`started_at` on the job document before the (potentially slow) detection work begins.
- Frontend: `DetectionProgress` animates a bar from 0% to 90% uniformly over `estimatedSeconds` (using `startedAt`, so a page refresh reconstructs the same animation rather than resetting it), holds at 90% if processing runs long, and only jumps to 100% when the backend reports `status === "completed"` — never from elapsed time alone.

## 8. Testing

69 new tests were added across:

- `tests/zipsubmission/test_zip_extractor.py` (15) — valid extraction, Zip Slip, zip bombs (ratio + total size + file count), corrupted/empty/non-ZIP archives, nested archives, encrypted entries, duplicate entries, directory entries.
- `tests/zipsubmission/test_grouping.py` (12) — extension grouping (case-insensitive), same-student exclusion, multiple-same-extension files with no double counting, the exact weighted-average formula (equal sizes, unequal sizes, excluded failed/unsupported files, all-insufficient case), per-file breakdown, max-based pairwise aggregation.
- `tests/zipsubmission/test_zip_orchestration.py` (8) — end-to-end ZIP-aware detection: results shape, 0–100 score scale, near-identical vs. independent submissions, same-student files never compared, mixed supported/unsupported content, empty batch.
- `tests/test_weights_schema.py` (8) — defaults, sum-to-100 enforcement, range validation for both weight groups.
- `tests/test_progress_estimation.py` (10) — the exact tokens/seconds reference table, zero/negative tokens, the small-job floor, combined text+code counting without double-counting.
- `tests/test_cluster_threshold.py` (9) — 0/40/100 boundary behavior, strict-greater-than semantics, excluded-document safety, `None`-score handling, the separate similarity-union threshold.
- `tests/test_detection_orchestration_zip_weights.py` (7) — full end-to-end orchestration integration test with mocked repositories: mixed normal+ZIP submissions, configured weights persisted on the report, ZIP aggregation persisted, progress-info stage sequence, fingerprint sensitivity to weights.

**Full suite result:** `158 passed, 2 skipped` — the original 89-test
suite (Phase 1) is included unmodified and still green, confirming no
regression to existing text-only or code-plagiarism behavior.

## 9. Known limitations

- **ZIP-vs-individual-file cross-comparison is not implemented.** A ZIP
  submission is only compared against other ZIP submissions in the batch
  (via `run_zip_aware_detection`), and an individual single-file submission
  is only compared against other individual submissions (via the
  unchanged normal pipeline). If one student submits a ZIP and another
  submits a single `.py` file for the same assignment, those two are
  **not** currently cross-compared against each other, even though they
  both appear in the same merged results/report. This was a deliberate
  scope decision given the spec's primary emphasis on ZIP-vs-ZIP
  cross-student comparison; extending `zip_orchestration.py` to also
  accept "virtual single-file ZIPs" for non-ZIP submissions would close
  this gap in a follow-up.
- The frontend weight sliders are currently wired into the teacher
  submissions page only; they are not yet persisted as a "remember my last
  weights" UI convenience (by design — the spec is explicit that weights
  are execution-only, never a stored default).
- Token-based estimation for ZIP submissions re-runs the lightweight
  extraction step once purely for counting purposes (separately from the
  full detection pass), which is a small amount of duplicated work in
  exchange for not having to restructure `zip_orchestration.py` to expose
  intermediate token counts.
