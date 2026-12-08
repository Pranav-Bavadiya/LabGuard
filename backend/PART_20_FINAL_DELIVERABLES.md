# LabGuard Code-Plagiarism Extension — Final Deliverables Summary (Part 20)

## 1. Architecture discovered (Part 1)

- **Text pipeline** (`app/services/detection_service.py`): `PlagiarismDetector.detect()`
  runs a 12-stage pipeline (preprocessing → shingling → MinHash/LSH candidate
  filtering → greedy string tiling → passage merging → stylometry →
  weighted scoring with `alpha=0.6 (raw) / beta=0.3 (positional) / gamma=0.1
  (stylometry)` → symmetric-similarity enforcement) and returns
  `{doc_id: [doc_id, doc_group, overall_score]}` where
  `doc_group[target_id] == [passages_list, pair_score]`.
- **Orchestration** (`app/services/detection_orchestration_service.py`):
  loads submissions → builds `Document` objects via
  `DocumentManagementService.get_document_content()` → calls
  `detector.detect(documents)` → saves the report.
- **Storage shape**: MongoDB documents are schema-less; `report_repository.py`
  stores the `results` dict exactly as produced, and `report_service.py` /
  `cluster_service.py` both unpack the same `[doc_id, doc_group, score]` /
  `[passages_list, score]` lists **positionally**, so that shape could never
  change.
- **Document parsing**: `DocumentParser` (`storage/docx_parser.py`) extracts
  and whitespace-normalizes text from PDF/DOCX/TXT — fine for prose, unusable
  for code (normalization collapses significant whitespace/newlines).
- No existing code-plagiarism detection, AST handling, or tokenizer existed
  anywhere in the codebase before this work.

## 2. New architecture (Part 2–9)

```
app/plagiarism/
  common/
    models.py          Segment / SegmentedDocument / ExtractionResult dataclasses
    segmentation.py     splits one uploaded file into text + code segments
  code/
    languages.py        tree-sitter-language-pack wrapper, extension/fence/heuristic
                         language detection (one path for every language — Part 2 FINAL
                         INSTRUCTION: tree-sitter for all languages, no approximation)
    ast_normalize.py     scope-aware identifier canonicalization, literal categorization
    ast_features.py      subtree digests (SHA-256), node-type histogram, parent-child pairs
    ast_compare.py       exhaustive pairwise AST comparison, IDF rarity weighting
    tokenizer.py         tree-sitter-leaf-based tokenization (mirrors ast_normalize)
    winnowing.py         k-gram generation + Winnowing (deterministic, O(n), rightmost-min)
    token_compare.py     exhaustive pairwise token-fingerprint comparison, IDF weighting
    aggregate.py         combines AST + token evidence into one CodeComparisonEvidence
  orchestration/
    pipeline.py          unify_results(): merges code evidence into the EXISTING
                         text-results shape, additive code_evidence dict
app/storage/
  structured_extractor.py  position-preserving extraction (pdf/docx/txt/code),
                            independent of the existing whitespace-normalizing DocumentParser
```

Everything downstream of `unify_results()` — `report_repository.py`,
`report_service.py`, `cluster_service.py` — needed only **additive** changes
(an optional `code_evidence` parameter/field); none of their existing
unpacking logic was touched.

## 3. Files created

- `app/plagiarism/{common,code,orchestration,reports}/__init__.py`
- `app/plagiarism/common/models.py`, `common/segmentation.py`
- `app/plagiarism/code/languages.py`, `ast_normalize.py`, `ast_features.py`,
  `ast_compare.py`, `tokenizer.py`, `winnowing.py`, `token_compare.py`,
  `aggregate.py`
- `app/plagiarism/orchestration/pipeline.py`
- `app/storage/structured_extractor.py`
- `tests/plagiarism/{__init__,test_segmentation,test_ast_pipeline,
  test_token_pipeline,test_aggregate_pipeline,test_text_regression,
  test_end_to_end}.py`

## 4. Files modified (all additive — no existing behavior removed)

- `app/services/detection_orchestration_service.py` — `DETECTION_VERSION`
  "1"→"2"; added `_load_submission()`; wired segmentation + `unify_results()`
  into `_process_detection_job()` with a try/except fallback to text-only
  results if the code pipeline raises.
- `app/repositories/report_repository.py` — `create_report()` gained an
  optional `code_evidence` parameter, stored under `"code_evidence"`.
- `app/services/report_service.py` — pass-through `code_evidence` parameter;
  `_format_report()` additively sets `comparison["code_evidence"]` when
  present.
- `requirements.txt` — added `tree-sitter>=0.23,<0.27` and
  `tree-sitter-language-pack>=0.2.0`.

## 5. Mechanism explanations & exact formulas

### 5.1 Segmentation (`common/segmentation.py`)
Three signals, in priority order: file extension → markdown fenced code
blocks → a conservative tree-sitter-backed heuristic (requires both
`error_ratio ≤ 0.05` **and** ≥2 strict structural node types — function/class
defs, if/for/while/do, call expressions, assignments, import/return
statements) for extensionless/`.txt` content. Ambiguous content stays text
(never guessed into code).

### 5.2 AST pipeline (`ast_normalize.py` → `ast_features.py` → `ast_compare.py`)
- Every language parsed via **tree-sitter-language-pack** exclusively — no
  per-language hand-rolled parser (e.g. no Python `ast` module), satisfying
  the explicit "tree-sitter for all languages" instruction.
- Normalization: identifiers → `ID_<n>` (canonicalized **per lexical scope**,
  reset at each function/class/lambda boundary — not one global counter per
  file, which would misalign the same function embedded at different file
  positions); numeric/string/char literals → category tokens; comments
  dropped; keywords/operators/punctuation preserved verbatim.
- Subtree fingerprints: recursive SHA-256 digest of each subtree's full
  structural signature (deterministic, exact — never MinHash/LSH).
- Rarity weighting (IDF-style, shared with the token pipeline):
  `weight(digest) = max(0, ln((corpus_size+1)/(doc_frequency+1)) + ε)`.
- `whole_program_similarity = 0.5·subtree_overlap + 0.3·pairs_cosine +
  0.2·histogram_cosine`, where `subtree_overlap` is the weighted-mass
  containment similarity of shared subtree digests, and
  `pairs_cosine`/`histogram_cosine` are cosine similarities of parent-child
  node-type pairs / node-type histograms respectively — blended in because
  pure subtree-digest overlap is **oversensitive to a single changed
  token** (every ancestor subtree containing that token gets a different
  hash), which would otherwise collapse a near-identical program's score
  toward an unrelated one's.

### 5.3 Token pipeline (`tokenizer.py` → `winnowing.py` → `token_compare.py`)
- Tokens are tree-sitter leaf nodes (not a whitespace split), normalized
  identically to the AST pipeline (same scope-aware canonicalization) so
  both branches agree on "the same identifier."
- K-grams (`DEFAULT_K=15`) → SHA-256 hash each → Winnowing (`DEFAULT_W=4`,
  O(n) monotonic-deque, **rightmost-minimum** tie-break) selects a sparse,
  deterministic fingerprint set — exact, never approximate.
- Boilerplate handling is **soft IDF weighting by default** (same formula as
  5A), not hard exclusion — a hard document-frequency cutoff was tried first
  and found to catastrophically suppress genuine widescale-copying evidence
  in small corpora (see §7). A hard exclusion is still applied, but only to
  near-universal fingerprints (`document_frequency_ratio ≥ 0.95`) in a corpus
  of `≥10` documents (both thresholds configurable, not hardcoded at call
  sites).
- `whole_file_similarity` = IDF-weighted containment similarity of shared
  fingerprints over each side's own (non-boilerplate) fingerprint mass.

### 5.4 Aggregation (`aggregate.py`)
`code_score = (ast_weight·ast_similarity + token_weight·token_similarity) /
(ast_weight+token_weight)`, default `ast_weight=token_weight=0.5`. If only
one branch is usable, that branch's score is used directly and the status
says so (`completed_ast_only` / `completed_token_only`). If **neither**
branch is usable, `code_score` is `None` — never silently `0.0`.

### 5.5 Unified aggregation (`orchestration/pipeline.py`)
- Per-document text/code weights = proportion of eligible characters
  (`text_chars / (text_chars + code_chars)`), Part 7.1 Case C.
- A submission with **no code anywhere** gets `code_weight == 0`, so its
  unified overall score reduces to exactly `1.0 × text_score` — bit-for-bit
  identical to the pre-existing pipeline (verified by the mandatory
  regression suite, §8).
- Per-pair code score = **maximum** across all (code-segment-A ×
  code-segment-B) combinations for that document pair — never averaged,
  per Part 8 ("a simple average can hide copied content").
- A missing/failed code comparison for a pair falls back to that pair's
  **text-only** score, never to `0.0`.
- `code_evidence` is a fully separate, additive dict — the existing
  `[doc_id, doc_group, score]` / `[passages_list, score]` shapes are never
  altered, only read from and reproduced.

## 6. Dependencies added

```
tree-sitter>=0.23,<0.27
tree-sitter-language-pack>=0.2.0
```
`tree-sitter-languages` was tried first and rejected: it has no wheels for
Python ≥3.12/3.13. `tree-sitter-language-pack` supports ~370 languages and
is the single, uniform parser source for every language in this system —
no language gets a bespoke hand-written parser.

## 7. Problems found and fixed during development

1. **Fence-boundary leakage** in `segmentation.py` — the closing/opening
   fence marker lines leaked into the adjacent text segment; fixed with
   explicit `full_block_end`/`fence_line_start` offsets.
2. **Heuristic false-positive on English prose** — "in" parsed as a JS
   `binary_expression`, misclassifying prose as JavaScript; fixed by
   removing ambiguous node types from the structural-signal set and
   tightening the error-ratio threshold to 0.05.
3. **Single-token-edit over-penalization** in AST subtree-overlap scoring —
   fixed by blending in histogram/pairs cosine similarity (§5.2).
4. **Boilerplate hard-exclusion suppressing genuine plagiarism** — a 0.6
   document-frequency cutoff wrongly zeroed out a verbatim renamed-variable
   copy in a 3-document corpus; fixed by switching to soft IDF weighting as
   the primary mechanism (§5.3).
5. **Global (file-wide) identifier canonicalization misaligning partial
   copies** — the same function embedded at different file positions got
   different canonical IDs; fixed with scope-stack-based canonicalization
   reset at function/class/lambda boundaries, applied identically in both
   the AST normalizer and the tokenizer.
6. **Code-only submission batches producing no comparison entries at all** —
   the text pipeline's own early-exit path (zero shingles — i.e. every
   submission has empty text content) returns an *empty* `doc_group` for
   every document, not one zero-valued entry per pair. `unify_results()`
   originally only enriched targets already present in `doc_group`, so a
   fully code-only batch surfaced **no** pairwise results whatsoever,
   regardless of how strong the underlying code evidence was. Fixed by
   unioning in every other document that has non-empty code segments on
   **both** sides of the pair — but *only* when code is genuinely present,
   so a text-only pair that the text pipeline legitimately didn't flag (via
   normal LSH candidate filtering) is never polluted with a synthetic
   zero-valued entry. This distinction is exactly what the mandatory
   text-regression suite (§8) exists to protect, and both scenarios are now
   covered by dedicated tests (`test_end_to_end.py::test_case_code_only_*`,
   `test_text_regression.py`).

## 8. Test results

```
backend/tests/                      89 passed, 2 skipped, 0 failed
  tests/test_pipeline.py                        (pre-existing, unmodified)
  tests/test_gst.py                             (pre-existing, unmodified)
  tests/test_lsh.py                             (pre-existing, unmodified)
  tests/test_minhash.py                         (pre-existing, unmodified)
  tests/test_preprocessing.py                   (pre-existing, unmodified)
  tests/test_document_parser.py                 (pre-existing, unmodified)
  tests/plagiarism/test_segmentation.py          8 passed
  tests/plagiarism/test_ast_pipeline.py          13 passed  (Part 16.2 cases A–J)
  tests/plagiarism/test_token_pipeline.py        25 passed  (Part 16.3)
  tests/plagiarism/test_aggregate_pipeline.py     9 passed  (Part 16.4)
  tests/plagiarism/test_text_regression.py        4 passed  (Part 16.5 — MANDATORY)
  tests/plagiarism/test_end_to_end.py             6 passed  (Part 16.6 — text-only / code-only / mixed)
```
The mandatory text-regression suite proves `unify_results()` output is
value-identical to plain `PlagiarismDetector.detect()` output for text-only
batches, including the single-document case and the "no LSH candidates
found" case. **Zero regressions** in the pre-existing test suite.

## 9. DB / API / frontend compatibility

- **MongoDB**: `report_repository.create_report()` stores one new optional
  key, `code_evidence` (defaults to `{}`); every existing key is unchanged.
- **API**: `report_service._format_report()` additively sets
  `comparison["code_evidence"]` only when present; all existing response
  fields are unchanged.
- **Frontend**: **no frontend changes were made.** The additive
  `code_evidence` field satisfies the minimum backend/API bar from Part 11
  ("only where required"), but nothing in the Next.js frontend currently
  reads or displays it. This is a known limitation — see §10.

## 10. Known limitations / remaining TODOs

- **No frontend surface for code evidence.** The data is in the API
  response but there is no UI to show per-pair AST/token breakdowns,
  matched regions, or language info to a reviewer.
- **Small-corpus IDF weighting is inherently weak for exactly 2
  documents.** Document-frequency-based rarity weighting cannot
  distinguish "boilerplate" from "copying" when the corpus is only the
  pair being compared (every shared fingerprint is trivially present in
  100% of a 2-document corpus). In real usage this is mitigated because
  `corpus_df`/`corpus_size` are always computed over the *entire* submission
  batch (see `CodePipelineRunner.prepare()`), not per-pair, so this only
  matters for an assignment with exactly two submissions.
- **ZIP/multi-file submissions are explicitly out of scope** for this phase,
  per the spec, and were not implemented.
- **Tree-sitter's error recovery is very tolerant** — some genuinely
  malformed inputs may still parse with a low enough error ratio to be
  treated as `completed` rather than `parse_failed`; the `MAX_USABLE_ERROR_RATIO`
  thresholds (0.4 for AST, 0.4 for tokens, 0.05 for the heuristic
  language-detection path) are configurable but not exhaustively tuned
  against a large real-world corpus of broken student code.
- **Performance**: AST/token pipelines run exhaustively (every pair, every
  segment combination) with no candidate filtering, as the spec requires at
  this scale (~100 submissions). This has not been load-tested beyond the
  small corpora used in the test suite; Part 14's performance notes were not
  independently benchmarked.
