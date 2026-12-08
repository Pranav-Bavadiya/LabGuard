# Detection progress bar: always visible

## Behaviour
- The bar is visible from the first render after "Run Plagiarism Check" (starts at 3%),
  even when the backend has not sent `estimated_seconds`.
- With no estimate it eases up to 30% over ~10 s and HOLDS at 30%.
- If `estimated_seconds` arrives later, the bar keeps going from where it is toward 90%
  (it never moves backwards: percent = max(fallback, estimate-based)).
- 100% is shown ONLY when the backend status is "completed".
- On completion the card stays at 100% for 1 s, then redirects to the report (once).
- The label shows "Loading submissions..." when the backend stage is "loading".

## Files changed
- src/components/ui/detection-progress.tsx
    * bar always rendered; fallback ramp 3% -> 30% (constants at top of file)
    * start time = earlier of (card mount, server start) so the bar never jumps back
    * new optional `stage` prop
    * fixed ESLint errors: impure Date.now() in useRef, setState inside effect
- src/app/dashboard/teacher/courses/[courseId]/assignment/[assignmentId]/submissions/page.tsx
    * passes `stage` to <DetectionProgress />
    * 1 s hold at 100% before redirect (COMPLETION_HOLD_MS), timer cleaned up on unmount
- src/features/teacher/api.ts
    * job polling every 1.5 s instead of 3 s while starting/processing

## Tuning
Edit the constants at the top of detection-progress.tsx:
  MIN_VISIBLE_PERCENT = 3, FALLBACK_CAP_PERCENT = 30, FALLBACK_RAMP_SECONDS = 10
and COMPLETION_HOLD_MS in the submissions page.
