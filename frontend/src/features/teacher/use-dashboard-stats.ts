import { useMemo } from "react";
import { useQueries } from "@tanstack/react-query";
import { Course, Assignment, fetchAssignments, fetchSubmissions } from "./api";
import { countPending } from "./submission-stats";

export interface TeacherDashboardStats {
  studentsEnrolled: number;
  pendingSubmissions: number;
  isLoading: boolean;
  isError: boolean;
}

export function useTeacherDashboardStats(
  courses: Course[] | undefined
): TeacherDashboardStats {
  // studentsEnrolled = number of UNIQUE student ids across all of the teacher's courses
  const studentsEnrolled = useMemo(() => {
    if (!courses) return 0;
    const uniqueIds = new Set<string>();
    for (const course of courses) {
      for (const id of course.studentIds ?? []) {
        uniqueIds.add(id);
      }
    }
    return uniqueIds.size;
  }, [courses]);

  // Lookup of enrolled student IDs by course ID
  const courseStudentIdsMap = useMemo(() => {
    const map = new Map<string, string[]>();
    if (courses) {
      for (const course of courses) {
        map.set(course.id, course.studentIds ?? []);
      }
    }
    return map;
  }, [courses]);

  // a. useQueries over courses -> assignments, with the SAME queryKey/queryFn as useAssignments: ["assignments", courseId] (fetchAssignments).
  // Enable (a) only when courses is loaded and non-empty. Use staleTime 60_000 for these dashboard reads.
  const isCoursesLoaded = Boolean(courses && courses.length > 0);
  const assignmentQueries = useQueries({
    queries: (courses ?? []).map((course) => ({
      queryKey: ["assignments", course.id],
      queryFn: () => fetchAssignments(course.id),
      staleTime: 60_000,
      enabled: isCoursesLoaded,
    })),
  });

  // Collect all PUBLISHED assignments across all courses
  const publishedAssignments = useMemo(() => {
    const published: Assignment[] = [];
    for (const query of assignmentQueries) {
      if (query.data) {
        for (const assignment of query.data) {
          if (assignment.status === "published") {
            published.push(assignment);
          }
        }
      }
    }
    return published;
  }, [assignmentQueries]);

  // b. useQueries over every PUBLISHED assignment -> submissions, with the SAME queryKey/queryFn as useSubmissions: ["submissions", assignmentId] (fetchSubmissions).
  // Enable (b) only for assignments that exist. Use staleTime 60_000 for these dashboard reads.
  const submissionQueries = useQueries({
    queries: publishedAssignments.map((assignment) => ({
      queryKey: ["submissions", assignment.id],
      queryFn: () => fetchSubmissions(assignment.id),
      staleTime: 60_000,
      enabled: Boolean(assignment.id),
    })),
  });

  // e. isLoading = any needed query is loading for the first time.
  //    isError = any query errored.
  const isAssignmentsLoading = assignmentQueries.some((q) => q.isLoading);
  const isSubmissionsLoading = submissionQueries.some((q) => q.isLoading);
  const isLoading = courses === undefined || isAssignmentsLoading || isSubmissionsLoading;

  const isError =
    assignmentQueries.some((q) => q.isError) ||
    submissionQueries.some((q) => q.isError);

  // d. Compute with useMemo using countPending from submission-stats.ts, with the enrolled ids of the assignment's course.
  const pendingSubmissions = useMemo(() => {
    if (!courses || courses.length === 0 || publishedAssignments.length === 0) {
      return 0;
    }

    let totalPending = 0;
    for (let i = 0; i < publishedAssignments.length; i++) {
      const assignment = publishedAssignments[i];
      const submissions = submissionQueries[i]?.data ?? [];
      const enrolledIds = courseStudentIdsMap.get(assignment.courseId) ?? [];
      totalPending += countPending(enrolledIds, submissions);
    }

    return totalPending;
  }, [courses, publishedAssignments, submissionQueries, courseStudentIdsMap]);

  return {
    studentsEnrolled,
    pendingSubmissions,
    isLoading,
    isError,
  };
}
