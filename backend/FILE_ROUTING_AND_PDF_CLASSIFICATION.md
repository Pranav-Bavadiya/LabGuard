# File routing and PDF code/text classification

## Routing (by extension, never by guessing content)

| File kind | Extensions | Goes to |
|---|---|---|
| Source code | `.py .c .h .cpp .cc .cxx .hpp .hh .hxx .java .js .jsx .mjs .cjs .ts .tsx .go .rb .php .cs .rs .kt .kts .swift .scala .sql .sh .bash .m .lua .r .pl .hs .ml .pyw` | **Code pipeline only.** Whole file = one CODE segment, language from the extension (AST + token). Never GST / POS / stylometry. |
| Documents | `.txt .md .markdown .doc .docx` (+ other plain-text files) | **Text pipeline only.** Whole extracted content = TEXT. No language detection; Markdown fences or pasted code do not change routing. |
| Jupyter | `.ipynb` | Unchanged: markdown cells → text, code cells → one code segment, raw cells/outputs ignored. |
| PDF | `.pdf` | **Content-level classification** (below): each region goes to its own pipeline. |
| ZIP | detected by magic bytes | Unchanged architecture and security checks; every extracted file follows the rules above. |

Entry point: `app/plagiarism/common/segmentation.py::segment_document`.

## PDF classification

Code: `app/plagiarism/common/pdf_segmentation.py` (layout + regions) and
`app/plagiarism/common/code_detection.py` (line evidence, language
signatures, tree-sitter validation).

1. **One extraction pass** (`storage/structured_extractor.py`, pdfplumber, already a dependency).
   Per page it keeps the legacy `extract_text()` output (so a text-only PDF's
   text-pipeline input is byte-identical to `DocumentParser.parse`) and per-line
   layout: x/y position, dominant font, size, a monospace flag (font name *or*
   equal glyph widths), glyph width.
2. **Layout normalisation**: paragraph breaks from vertical gaps, indentation from
   the page margin, running headers/footers and page numbers (ignored for code
   continuity), editor/LaTeX listing line numbers, and literal ```` ``` ```` fences.
   Monospace is only used as a signal when the document mixes fonts.
3. **Line scoring**: structural patterns (definitions, control flow, imports,
   declarations, assignments, calls, braces/semicolons, operators, identifier shapes)
   minus prose evidence (sentence-shaped word runs, stopwords, sentence punctuation).
   Words like `if`/`for`/`class`/`return` only count inside code syntax.
4. **Region growing**: only strong code lines start a region; code-compatible lines
   (comments, braces, short statements) extend it; a short prose-looking run is
   absorbed only when it sits *inside* code (same code font, or indented under the
   code with no paragraph gap, e.g. docstrings). Font switches and prose paragraphs end
   a region. Regions continue across page breaks.
5. **Verdict** per region: `0.50 × structure + 0.35 × tree-sitter parse quality +
   0.15 × monospace share` (renormalised over available signals).
   `≥ 0.55` CODE, `≥ 0.35` UNCERTAIN, else TEXT. Language comes from signature ranking
   plus parsing only the top ≤ 3 candidates. Parse errors lower confidence but cannot
   veto strongly structured code; blocks with < 2 lines or < 40 chars never exceed
   UNCERTAIN.
6. **Output**: ordered `Segment`s with `page_number`/`page_end`, `line_start`/`line_end`,
   `sequence`, `bboxes`, `language`, `confidence`, `classification`
   (`code`/`text`/`uncertain`) and `classification_score`. UNCERTAIN regions are routed
   to text with confidence LOW and a warning, so nothing is discarded. Code indentation
   is rebuilt from x-positions so Python stays parseable. `Segment.to_dict()` gives a
   compact view.

### How PDF portions reach the existing pipelines

* **Code segments** go to `CodePipelineRunner` (AST + token, unchanged). Each region
  is its own segment, so languages are never mixed in one AST input; segments are
  compared only with same-language segments, and the most suspicious pair wins.
  Report `code_evidence.segment_pairs` gains `segment_a_pages`/`segment_b_pages` for PDF segments.
* **Text segments** are joined (paragraph breaks kept) and normalised exactly like
  other prose, then sent to `PlagiarismDetector.detect` (GST / POS / style, unchanged).
  Code never enters this text.
* A PDF with no code regions uses the legacy-identical text, so text-only results
  are unchanged.

### Detection loader (`services/detection_orchestration_service.py`)

* Each file is read from GridFS once per run (bytes are passed into `_load_submission`)
  and extracted once.
* Text-only `.md` submissions are analysed (previously silently dropped because the
  legacy parser does not accept `.md`).
* Scanned / image-only PDFs: rejected at upload with a 400 *"…may be a scanned or
  image-only PDF; OCR is not supported…"*; if one is already stored, detection skips
  it with the same message in the log.

## ZIP submission scoring: pairwise score is now size-weighted, not max (follow-up fix)

A ZIP submission's own overall score (`zipsubmission/grouping.py::weighted_zip_score`)
has always been a **file-size-weighted average** of each file's best match: `sum(size_i *
score_i) / sum(size_i)`. The submission-to-submission **pairwise** score shown per compared
student (`zipsubmission/grouping.py::aggregate_pairwise_file_scores_to_submission_pair`,
wired up in `zip_orchestration.py`) previously took the **max** across that pair's matching
files instead. That mismatch let a single small, heavily-copied file push the pairwise
number (e.g. 86.8%) far above the submission's own, size-weighted score (e.g. 63%) even
though the pairwise number is built from the very same file comparisons — and because
clustering (`services/cluster_service.py`) gated on each student's *own* score (until the clustering fix below) against the
professor's threshold, two students could sit well above the threshold pairwise yet never
be clustered, because their own (diluted) scores stayed below it.

Both numbers now use the same formula. The pairwise score is a file-size-weighted average
across the file-pairs compared between the two submissions, weighting each file-pair by the
combined size of the two files in it:

```
PairScore = sum((size_a_i + size_b_i) * score_i) / sum(size_a_i + size_b_i)
```

A file-pair whose two files are both 0 bytes contributes no weight (excluded, same
convention as `weighted_zip_score`). This does not change the per-file "best match" selection
used inside a submission's own score (still max, by design — Part 8), only how several
file-pair scores between the *same two submissions* are collapsed into one pairwise number.

**Files changed:** `zipsubmission/grouping.py` (`aggregate_pairwise_file_scores_to_submission_pair`
rewritten), `zipsubmission/zip_orchestration.py` (now looks up and passes each file's size
instead of just its key). **Tests:** `tests/zipsubmission/test_grouping.py` (old
max-vs-average test replaced with weighted-average, size-weighting, and zero-size-exclusion
tests) and a new end-to-end test in `tests/zipsubmission/test_zip_orchestration.py`
(`test_pairwise_submission_score_is_size_weighted_not_max_of_one_file`) with two students
sharing one small identical file but each having a large, unrelated second file — asserting
the pairwise score is pulled down by the large file rather than staying near the small
file's ~1.0 match, and that it now lands close to the submission's own overall score.

## Clustering: pairwise score >= threshold, same rule for every submission (follow-up fix)

`services/cluster_service.py` now uses one rule for single-file and ZIP submissions alike:

1. Every submission is one student node.
2. Two students get an edge when their pairwise similarity is **greater than or equal to**
   the assignment's plagiarism threshold (the 0–100 value set when creating the assignment
   and saved with each report). The pairwise similarity is read exactly as the report UI
   shows it (stored 0–1 value × 100, one decimal place), so a pair shown as "70.0%" is an
   edge at a 70% threshold.
3. Edges are merged with union-find (`utils/disjoint_set.py`, path compression + union by
   size); every group of two or more students is a cluster, largest first.

A student's own overall score is not used. A 0% pair is never an edge (so a threshold of 0
does not lump unrelated students together), and a submission whose analysis failed (overall
score `None`) is left out.

This replaces the earlier rule (own score strictly above the threshold to be eligible, then a
fixed 50% pairwise floor to join). For ZIP submissions that chained everyone together,
because same-task code files score 50–64% against each other: a real 10-student run gave one
cluster of 7. With the new rule and a 70% threshold the same run gives the two real groups of
3; any threshold from 63.7% to 73.5% does, while 63.6% or lower also joins them through the
63.6% pair between pdb1 and pdb4.

**Files changed:** `services/cluster_service.py` (rewritten), plus wording only in
`db/schemas/assignment_schema.py`, `repositories/assignment_repository.py`,
`repositories/report_repository.py`, the threshold help text in
`frontend/src/components/ui/create-assignment-form.tsx`, a comment in
`frontend/src/features/teacher/api.ts`, and `ZIP_SUBMISSION_DELIVERABLES.md` section 6.
**Tests:** `tests/test_cluster_threshold.py` rewritten for the new rule (the 10-student run
across thresholds, the `>=` boundary, the one-decimal display rounding, own scores ignored,
DSU linking through a shared student, several clusters, one-directional pairs, thresholds 0
and 100, failed analyses, a mixed single-file/ZIP report, real ZIP and single-file detection
runs feeding the clustering, and the service reading the threshold from the report).

## Known limitations

* Multi-column PDF layouts are read line-by-line across columns.
* Listing line numbers are stripped, but the indentation after them cannot be
  recovered (fine for brace languages; Python in numbered listings parses less well).
* Program output that is itself valid code (e.g. `Mean = 4.5` lines) can be read as code.
* Code wrapped by the PDF producer onto a continuation line keeps the break.
* No OCR.
* Legacy binary `.doc` is routed to the text pipeline but, as before, python-docx
  cannot extract it (only `.docx` is readable).
