# Route cleanup: one teacher route tree

All teacher course pages now live ONLY under `/dashboard/teacher/courses/**`.
The older duplicate tree `/dashboard/course/**` was removed.

## Removed
- `src/app/dashboard/course/[courseId]/assignment/[assignmentId]/submissions/page.tsx`
  (older submissions page: no weights toggle, no progress bar)
- `src/app/dashboard/course/[courseId]/assignment/[assignmentId]/page.tsx`
  (prototype page with hard-coded mock data, unreachable from the UI)

## Moved
- `dashboard/course/[courseId]/page.tsx` -> `dashboard/teacher/courses/[courseId]/page.tsx`

## Changed
- `submissions/page.tsx` (teacher tree): added the "View Clusters" button and the
  cluster results panel that previously existed only on the older page.
- `components/ui/assignment-item.tsx`, `components/ui/course-card.tsx`,
  teacher `history/page.tsx`, `report/page.tsx`, `submissions/page.tsx`:
  all links now point to `/dashboard/teacher/courses/...`.

## Added
- `src/app/dashboard/teacher/layout.tsx`: role guard, students are sent to
  `/dashboard/student` if they open a teacher URL.
- `next.config.ts` redirects:
  - `/dashboard/course/:path*` -> `/dashboard/teacher/courses/:path*` (old bookmarks)
  - `/dashboard/teacher/courses/:courseId/assignment/:assignmentId`
    -> `.../submissions`
