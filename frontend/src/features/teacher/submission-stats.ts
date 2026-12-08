export const isCompletedSubmission = (s: { status: string }): boolean =>
  s.status === "submitted" || s.status === "processing";

export function countSubmitted(
  enrolledIds: string[],
  submissions: { studentId: string; status: string }[]
): number {
  const enrolledSet = new Set(enrolledIds);
  const completedStudentIds = new Set<string>();

  for (const s of submissions) {
    if (enrolledSet.has(s.studentId) && isCompletedSubmission(s)) {
      completedStudentIds.add(s.studentId);
    }
  }

  return completedStudentIds.size;
}

export function countPending(
  enrolledIds: string[],
  submissions: { studentId: string; status: string }[]
): number {
  const uniqueEnrolledCount = new Set(enrolledIds).size;
  return Math.max(0, uniqueEnrolledCount - countSubmitted(enrolledIds, submissions));
}
