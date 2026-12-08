"use client";

import { useParams, useRouter } from "next/navigation";
import { useState, useMemo, useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";

import {
  useAssignment,
  useAssignmentClusters,
  useSubmissions,
  useCourseStudents,
  useDetectionJob,
  useRunPlagiarism,
  Submission,
  getStoredJobId,
  setStoredJobId,
  clearStoredJobId,
} from "@/features/teacher/api";
import { countSubmitted } from "@/features/teacher/submission-stats";

import { SubmissionRow } from "@/components/ui/submission-row";
import ClusterCard from "@/components/ui/ClusterCard";
import DetectionProgress from "@/components/ui/detection-progress";

import {
  Loader2,
  ArrowLeft,
  FileStack,
  Search,
  CheckCircle2,
  Clock,
  AlertCircle,
  Settings2,
  ChevronDown,
  ChevronUp,
} from "lucide-react";

import { toast } from "sonner";

type DetectionUiStatus = "idle" | "running" | "completed" | "error";

// After the backend reports "completed", keep the progress card on screen at
// 100% for a moment so short jobs don't flash past before the redirect.
const COMPLETION_HOLD_MS = 1000;

export default function TeacherAssignmentSubmissionsPage() {
  const { courseId, assignmentId } = useParams() as {
    courseId: string;
    assignmentId: string;
  };

  const router = useRouter();
  const queryClient = useQueryClient();

  // --------------------------------------------------
  // API DATA
  // --------------------------------------------------

  const { data: assignment, isLoading: loadingAssignment } =
    useAssignment(assignmentId);

  const { data: submissions, isLoading: loadingSubmissions } =
    useSubmissions(assignmentId);

  const { data: students, isLoading: loadingStudents } =
    useCourseStudents(courseId);

  const runPlagiarismMutation = useRunPlagiarism();

  // Clusters are fetched on demand (the query is created with enabled: false).
  const {
    data: clusterData,
    isFetching: isLoadingClusters,
    isError: isClusterError,
    error: clusterError,
    isFetched: hasFetchedClusters,
    refetch: refetchClusters,
  } = useAssignmentClusters(assignmentId);

  // --------------------------------------------------
  // UI STATE
  // --------------------------------------------------

  const [searchTerm, setSearchTerm] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");

  const [detectionStatus, setDetectionStatus] =
    useState<DetectionUiStatus>("idle");

  const [latestJobStatus, setLatestJobStatus] =
    useState<string | null>(null);

  const [jobId, setJobId] = useState<string | null>(null);

  // Weights panel is controlled independently.
  const [showWeights, setShowWeights] = useState(false);

  // --------------------------------------------------
  // PLAGIARISM WEIGHTS
  // --------------------------------------------------

  const [gstWeight, setGstWeight] = useState(50);
  const [posWeight, setPosWeight] = useState(30);
  const [styleWeight, setStyleWeight] = useState(20);

  const [astWeight, setAstWeight] = useState(60);
  const [tokenWeight, setTokenWeight] = useState(40);

  const textWeightTotal =
    gstWeight + posWeight + styleWeight;

  const codeWeightTotal =
    astWeight + tokenWeight;

  const weightsValid =
    textWeightTotal === 100 &&
    codeWeightTotal === 100;

  // --------------------------------------------------
  // DETECTION JOB
  // --------------------------------------------------

  const {
    data: job,
    isError: jobError,
    error: jobQueryError,
  } = useDetectionJob(jobId);

  const submissionCount = submissions?.length ?? 0;
  const canRunPlagiarism = submissionCount >= 2;

  const isRunningDetection =
    runPlagiarismMutation.isPending || Boolean(jobId);

  // Pending "hold at 100%, then redirect" timer (see COMPLETION_HOLD_MS).
  const redirectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (redirectTimerRef.current) {
        clearTimeout(redirectTimerRef.current);
        redirectTimerRef.current = null;
      }
    };
  }, []);

  // Restore running job after page refresh.
  useEffect(() => {
    if (!assignmentId) return;

    const storedId = getStoredJobId(assignmentId);

    if (storedId) {
      setJobId(storedId);
      setDetectionStatus("running");
    }
  }, [assignmentId]);

  // --------------------------------------------------
  // HANDLE JOB STATUS
  // --------------------------------------------------

  useEffect(() => {
    if (!job) return;

    const status = String(job.status ?? "").toLowerCase();

    if (status === "starting" || status === "processing") {
      setDetectionStatus("running");
      setLatestJobStatus(job.status);
      return;
    }

    if (status === "completed") {
      if (job.report_id) {
        // Already scheduled (effect re-ran with the same completed job).
        if (redirectTimerRef.current) return;

        setDetectionStatus("completed");
        setLatestJobStatus("completed");

        toast.success("Report ready! Redirecting...", {
          id: "detection-job",
        });

        const reportId = job.report_id;

        // Keep jobId set for a moment so the progress card stays visible at
        // 100%, then clean up and navigate.
        redirectTimerRef.current = setTimeout(() => {
          redirectTimerRef.current = null;

          clearStoredJobId(assignmentId);
          setJobId(null);

          queryClient.invalidateQueries({
            queryKey: ["assignmentReports", assignmentId],
          });

          router.push(
            `/dashboard/teacher/courses/${courseId}/assignment/${assignmentId}/report?report=${reportId}`
          );
        }, COMPLETION_HOLD_MS);
      } else {
        setDetectionStatus("idle");

        toast.info(
          "Not enough valid submissions to generate a report",
          { id: "detection-job" }
        );

        clearStoredJobId(assignmentId);
        setJobId(null);
      }

      return;
    }

    if (status === "failed") {
      setDetectionStatus("error");

      toast.error("Plagiarism detection failed", {
        id: "detection-job",
      });

      clearStoredJobId(assignmentId);
      setJobId(null);
    }
  }, [
    job,
    assignmentId,
    courseId,
    router,
    queryClient,
  ]);

  // --------------------------------------------------
  // HANDLE JOB API ERRORS
  // --------------------------------------------------

  useEffect(() => {
    if (!jobError) return;

    const message = (
      jobQueryError instanceof Error
        ? jobQueryError.message
        : String(jobQueryError ?? "")
    ).toLowerCase();

    if (message.includes("not found")) {
      clearStoredJobId(assignmentId);
      setJobId(null);
      setDetectionStatus("idle");

      toast.error(
        "Plagiarism job not found. Please try again.",
        { id: "detection-job" }
      );
    } else {
      toast.error(
        "Lost connection while checking job status. Refresh to resume.",
        { id: "detection-job" }
      );

      setDetectionStatus("error");
    }
  }, [jobError, jobQueryError, assignmentId]);

  // --------------------------------------------------
  // MERGE STUDENTS AND SUBMISSIONS
  // --------------------------------------------------

  const mergedSubmissions = useMemo(() => {
    if (!students || !submissions) return [];

    const statusWeight: Record<string, number> = {
      submitted: 1,
      processing: 4,
      failed: 3,
      not_submitted: 4,
    };

    const all = students.map((student) => {
      const submission = submissions.find(
        (s) => s.studentId === student.id
      );

      const studentName =
        student.fullName ||
        student.email ||
        "Unknown Student";

      if (submission) {
        return {
          ...submission,
          studentName,
        };
      }

      return {
        assignmentId,
        studentId: student.id,
        studentName,
        status: "not_submitted" as const,
      } as Submission;
    });

    return all
      .filter((s) => {
        const matchesSearch = (
          s.studentName || ""
        )
          .toLowerCase()
          .includes(searchTerm.toLowerCase());

        const matchesFilter =
          statusFilter === "all"
            ? true
            : statusFilter === "missing"
              ? s.status === "not_submitted"
              : s.status === "submitted" ||
                s.status === "processing";

        return matchesSearch && matchesFilter;
      })
      .sort((a, b) => {
        const weightA = statusWeight[a.status] || 99;
        const weightB = statusWeight[b.status] || 99;

        if (weightA !== weightB) {
          return weightA - weightB;
        }

        return (a.studentName || "")
          .toLowerCase()
          .localeCompare(
            (b.studentName || "").toLowerCase()
          );
      });
  }, [
    students,
    submissions,
    searchTerm,
    statusFilter,
    assignmentId,
  ]);

  const enrolledIds = useMemo(
    () => (students ?? []).map((s) => s.id),
    [students]
  );

  const submittedCount = useMemo(
    () => countSubmitted(enrolledIds, submissions ?? []),
    [enrolledIds, submissions]
  );

  const totalCount = students?.length || 0;

  // --------------------------------------------------
  // RUN PLAGIARISM CHECK
  // --------------------------------------------------

  const handleRunPlagiarismCheck = async (
    force = false
  ) => {
    if (isRunningDetection) return;

    if (!assignmentId || !courseId) {
      toast.error("Missing assignment or course ID");
      return;
    }

    if (!canRunPlagiarism) {
      toast.error(
        "At least 2 submissions required for plagiarism detection"
      );
      return;
    }

    if (!weightsValid) {
      toast.error(
        "Text and code weights must each total 100."
      );
      return;
    }

    const loadingToastId = toast.loading(
      "Starting plagiarism check...",
      { id: "detection-job" }
    );

    try {
      setDetectionStatus("running");
      setLatestJobStatus("starting");

      const result =
        await runPlagiarismMutation.mutateAsync({
          assignmentId,
          force,

          textWeights: {
            gst_coverage: gstWeight,
            pos_similarity: posWeight,
            style_divergence: styleWeight,
          },

          codeWeights: {
            ast_score: astWeight,
            token_score: tokenWeight,
          },
        });

      if (result.reused && result.report_id) {
        toast.info(
          "No new submissions since the last check. Showing the existing report.",
          { id: "detection-job" }
        );

        router.push(
          `/dashboard/teacher/courses/${courseId}/assignment/${assignmentId}/report?report=${result.report_id}`
        );

        return;
      }

      if (!result?.job_id) {
        throw new Error(
          "Detection job did not return a valid job id"
        );
      }

      setStoredJobId(assignmentId, result.job_id);

      setJobId(result.job_id);
      setLatestJobStatus(result.status || "starting");

      toast.dismiss(loadingToastId);
    } catch (error) {
      setDetectionStatus("error");

      console.error(
        "[plagiarism] Failed to run plagiarism check",
        error
      );

      const errorMessage =
        error instanceof Error
          ? error.message
          : "Failed to run plagiarism check";

      toast.error(errorMessage, {
        id: loadingToastId,
      });
    }
  };

  // --------------------------------------------------
  // VIEW CLUSTERS
  // --------------------------------------------------

  // document id -> student name, so cluster members show real names.
  const documentIdToStudentName = useMemo(() => {
    const studentIdToName = new Map(
      (students ?? []).map((student) => [
        student.id,
        student.fullName || student.email || "Unknown student",
      ])
    );

    return new Map(
      (submissions ?? [])
        .filter((submission) => Boolean(submission.documentId))
        .map(
          (submission) =>
            [
              submission.documentId as string,
              studentIdToName.get(submission.studentId) ||
                submission.studentName ||
                "Unknown student",
            ] as const
        )
    );
  }, [students, submissions]);

  const handleViewClusters = async () => {
    if (!assignmentId || isLoadingClusters) return;

    const result = await refetchClusters();

    if (result.error) {
      toast.error(
        result.error instanceof Error
          ? result.error.message
          : "Failed to fetch clusters"
      );
    }
  };

  // --------------------------------------------------
  // LOADING
  // --------------------------------------------------

  if (
    loadingAssignment ||
    loadingSubmissions ||
    loadingStudents
  ) {
    return (
      <div className="flex h-64 items-center justify-center">
        <Loader2 className="h-6 w-6 animate-spin text-slate-400" />
      </div>
    );
  }

  if (!assignment) {
    return (
      <div className="flex h-64 flex-col items-center justify-center space-y-4">
        <p className="font-medium text-slate-500">
          Assignment not found.
        </p>

        <button
          onClick={() =>
            router.push(`/dashboard/teacher/courses/${courseId}`)
          }
          className="font-medium text-blue-500 hover:text-blue-600"
        >
          Back to Course Detail
        </button>
      </div>
    );
  }

  // --------------------------------------------------
  // PAGE UI
  // --------------------------------------------------

  return (
    <div className="mx-auto max-w-6xl space-y-6">

      {/* ============================================ */}
      {/* HEADER */}
      {/* ============================================ */}

      <div className="space-y-5">

        {/* Assignment title */}

        <div className="flex items-center gap-4">

          <button
            onClick={() =>
              router.push(`/dashboard/teacher/courses/${courseId}`)
            }
            className="rounded-lg p-2 text-slate-500 transition-colors hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800"
          >
            <ArrowLeft className="h-5 w-5" />
          </button>

          <div className="min-w-0">
            <h1 className="flex flex-wrap items-center gap-3 text-2xl font-bold text-slate-900 dark:text-white">
              {assignment.title}

              <span className="rounded bg-blue-600 px-2 py-0.5 text-[10px] font-bold uppercase tracking-widest text-white">
                Submissions
              </span>
            </h1>

            <p className="mt-1 text-sm text-slate-500 dark:text-slate-400">
              Course:{" "}
              <span className="font-semibold">
                {courseId}
              </span>
              {" "}• Class Roster: {totalCount} students
            </p>
          </div>

        </div>

        {/* ======================================== */}
        {/* ACTION BAR */}
        {/* ======================================== */}

        <div className="flex flex-wrap items-center justify-between gap-3">

          {/* Left actions */}

          <div className="flex flex-wrap items-center gap-2">

            <button
              type="button"
              onClick={handleViewClusters}
              disabled={isLoadingClusters}
              className="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-semibold text-slate-700 transition-colors hover:bg-slate-100 disabled:cursor-not-allowed disabled:opacity-60 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              {isLoadingClusters ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Loading clusters...
                </>
              ) : (
                "View Clusters"
              )}
            </button>

            <button
              type="button"
              onClick={() =>
                router.push(
                  `/dashboard/teacher/courses/${courseId}/assignment/${assignmentId}/report`
                )
              }
              className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-semibold text-slate-700 transition-colors hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              View Latest Report
            </button>

            <button
              type="button"
              onClick={() =>
                router.push(
                  `/dashboard/teacher/courses/${courseId}/assignment/${assignmentId}/history`
                )
              }
              className="rounded-lg border border-slate-300 bg-white px-4 py-2 text-sm font-semibold text-slate-700 transition-colors hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
            >
              Report History
            </button>

            {/* WEIGHTS TOGGLE */}

            <button
              type="button"
              onClick={() =>
                setShowWeights((previous) => !previous)
              }
              aria-expanded={showWeights}
              aria-controls="plagiarism-weights-panel"
              className={`inline-flex items-center gap-2 rounded-lg border px-4 py-2 text-sm font-bold transition-colors ${
                showWeights
                  ? "border-blue-500 bg-blue-50 text-blue-700 dark:border-blue-500 dark:bg-blue-950/40 dark:text-blue-300"
                  : "border-slate-300 bg-white text-slate-700 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
              }`}
            >
              <Settings2 className="h-4 w-4" />

              {showWeights
                ? "Hide Weights"
                : "Configure Weights"}

              {showWeights ? (
                <ChevronUp className="h-4 w-4" />
              ) : (
                <ChevronDown className="h-4 w-4" />
              )}
            </button>

          </div>

          {/* Right actions */}

          <div className="flex flex-wrap items-center gap-3">

            <button
              type="button"
              onClick={(e) =>
                handleRunPlagiarismCheck(e.shiftKey)
              }
              disabled={
                !canRunPlagiarism ||
                isRunningDetection ||
                !weightsValid
              }
              title="Shift+click to re-run even if nothing changed"
              className="inline-flex items-center gap-2 rounded-lg bg-blue-600 px-5 py-2.5 text-sm font-semibold text-white transition-colors hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {isRunningDetection ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Detection Running...
                </>
              ) : (
                "Run Plagiarism Check"
              )}
            </button>

          </div>

        </div>

        {/* ======================================== */}
        {/* SUBMISSION STATISTICS */}
        {/* ======================================== */}

        <div className="flex flex-wrap items-center justify-between gap-4 rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">

          <div>
            <p className="text-[10px] font-bold uppercase tracking-widest text-slate-400">
              Submission Rate
            </p>

            <p className="text-2xl font-black text-slate-900 dark:text-white">
              {totalCount > 0
                ? Math.round(
                    (submittedCount / totalCount) * 100
                  )
                : 0}
              <span className="text-sm font-light text-slate-400">
                %
              </span>
            </p>
          </div>

          <div className="h-10 w-px bg-slate-200 dark:bg-slate-800" />

          <div>
            <p className="text-[10px] font-bold uppercase tracking-widest text-slate-400">
              Submissions Received
            </p>

            <p className="text-2xl font-black text-slate-900 dark:text-white">
              {submittedCount}
              <span className="text-sm font-medium text-slate-400">
                {" "}/ {totalCount}
              </span>
            </p>
          </div>

          {detectionStatus !== "idle" && (
            <div className="text-sm font-semibold text-slate-600 dark:text-slate-300">
              {detectionStatus === "running" &&
                `Detection ${latestJobStatus || "running"}`}
              {detectionStatus === "completed" &&
                "Report ready"}
              {detectionStatus === "error" &&
                "Detection error"}
            </div>
          )}

        </div>

      </div>

      {/* ============================================ */}
      {/* WEIGHTS CONFIGURATION PANEL */}
      {/* ============================================ */}

      {showWeights && (
        <div
          id="plagiarism-weights-panel"
          className="rounded-xl border-2 border-blue-200 bg-white p-5 shadow-sm dark:border-blue-900 dark:bg-slate-900"
        >

          <div className="mb-5 flex flex-wrap items-center justify-between gap-3">

            <div>
              <h2 className="flex items-center gap-2 text-base font-bold text-slate-900 dark:text-white">
                <Settings2 className="h-5 w-5 text-blue-600" />
                Plagiarism Detection Weights
              </h2>

              <p className="mt-1 text-xs text-slate-500 dark:text-slate-400">
                Configure the importance of each parameter for the next execution.
                These settings are not saved as defaults.
              </p>
            </div>

            <span className="rounded-full bg-blue-50 px-3 py-1 text-xs font-bold text-blue-700 dark:bg-blue-950 dark:text-blue-300">
              Execution-specific
            </span>

          </div>

          <div className="grid grid-cols-1 gap-8 md:grid-cols-2">

            {/* TEXT PIPELINE */}

            <div className="space-y-5 rounded-xl border border-slate-200 p-4 dark:border-slate-800">

              <div className="flex items-center justify-between">
                <h3 className="text-sm font-bold uppercase tracking-wider text-slate-700 dark:text-slate-200">
                  Text Pipeline
                </h3>

                <span
                  className={`rounded-lg px-3 py-1 text-s font-bold ${
                    textWeightTotal === 100
                      ? "bg-green-50 text-green-700 dark:bg-green-950 dark:text-green-300"
                      : "bg-red-50 text-red-600 dark:bg-red-950 dark:text-red-300"
                  }`}
                >
                  {textWeightTotal}/100
                </span>
              </div>

              {[
                {
                  label: "Measures how much wording matches between submissions.",
                  value: gstWeight,
                  set: setGstWeight,
                },
                {
                  label: "Checks if both texts use similar grammar patterns",
                  value: posWeight,
                  set: setPosWeight,
                },
                {
                  label: "Detects differences in writing style between submissions",
                  value: styleWeight,
                  set: setStyleWeight,
                },
              ].map((weight) => (
                <div
                  key={weight.label}
                  className="space-y-2"
                >

                  <div className="flex items-center justify-between">
                    <label className="text-s font-medium text-slate-600 dark:text-slate-300">
                      {weight.label}
                    </label>

                    <span className="text-s font-bold tabular-nums text-blue-600 dark:text-blue-400">
                      {weight.value}%
                    </span>
                  </div>

                  <input
                    type="range"
                    min={0}
                    max={100}
                    step={1}
                    value={weight.value}
                    disabled={isRunningDetection}
                    onChange={(e) =>
                      weight.set(Number(e.target.value))
                    }
                    className="w-full cursor-pointer accent-blue-600 disabled:cursor-not-allowed disabled:opacity-50"
                  />

                </div>
              ))}

            </div>

            {/* CODE PIPELINE */}

            <div className="space-y-5 rounded-xl border border-slate-200 p-4 dark:border-slate-800">

              <div className="flex items-center justify-between">
                <h3 className="text-sm font-bold uppercase tracking-wider text-slate-700 dark:text-slate-200">
                  Code Pipeline
                </h3>

                <span
                  className={`rounded-lg px-3 py-1 text-s font-bold ${
                    codeWeightTotal === 100
                      ? "bg-green-50 text-green-700 dark:bg-green-950 dark:text-green-300"
                      : "bg-red-50 text-red-600 dark:bg-red-950 dark:text-red-300"
                  }`}
                >
                  {codeWeightTotal}/100
                </span>
              </div>

              {[
                {
                  label: "Compares the structure and logic of code",
                  value: astWeight,
                  set: setAstWeight,
                },
                {
                  label: "Checks how much code content matches",
                  value: tokenWeight,
                  set: setTokenWeight,
                },
              ].map((weight) => (
                <div
                  key={weight.label}
                  className="space-y-2"
                >

                  <div className="flex items-center justify-between">
                    <label className="text-s font-medium text-slate-600 dark:text-slate-300">
                      {weight.label}
                    </label>

                    <span className="text-s font-bold tabular-nums text-blue-600 dark:text-blue-400">
                      {weight.value}%
                    </span>
                  </div>

                  <input
                    type="range"
                    min={0}
                    max={100}
                    step={1}
                    value={weight.value}
                    disabled={isRunningDetection}
                    onChange={(e) =>
                      weight.set(Number(e.target.value))
                    }
                    className="w-full cursor-pointer accent-blue-600 disabled:cursor-not-allowed disabled:opacity-50"
                  />

                </div>
              ))}

            </div>

          </div>

          {/* VALIDATION */}

          <div className="mt-5">

            {!weightsValid ? (
              <div className="rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/30 dark:text-red-300">
                <AlertCircle className="mr-2 inline h-4 w-4" />
                Both pipelines must total exactly 100 before running detection.
              </div>
            ) : (
              <div className="rounded-lg border border-green-200 bg-green-50 p-3 text-sm text-green-700 dark:border-green-900 dark:bg-green-950/30 dark:text-green-300">
                <CheckCircle2 className="mr-2 inline h-4 w-4" />
                All weights are valid. Ready to run plagiarism detection.
              </div>
            )}

          </div>

          {isRunningDetection && (
            <p className="mt-3 text-xs text-amber-600 dark:text-amber-400">
              Weight modifications are disabled while detection is running.
            </p>
          )}

          {/* RESET BUTTON */}

          <div className="mt-4 flex justify-end">

            <button
              type="button"
              disabled={isRunningDetection}
              onClick={() => {
                setGstWeight(50);
                setPosWeight(30);
                setStyleWeight(20);

                setAstWeight(60);
                setTokenWeight(40);
              }}
              className="rounded-lg border border-slate-300 px-4 py-2 text-xs font-semibold text-slate-600 transition-colors hover:bg-slate-100 disabled:opacity-50 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
            >
              Reset Default Weights
            </button>

          </div>

        </div>
      )}

      {/* ============================================ */}
      {/* DETECTION PROGRESS */}
      {/* ============================================ */}

      {isRunningDetection && (
        <DetectionProgress
          status={job?.status ?? latestJobStatus ?? "starting"}
          createdAt={job?.created_at}
          startedAt={job?.started_at}
          estimatedSeconds={job?.estimated_seconds}
          stage={job?.stage}
        />
      )}

      {/* ============================================ */}
      {/* CLUSTERS */}
      {/* ============================================ */}

      {isClusterError && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 dark:border-red-900/40 dark:bg-red-950/30 dark:text-red-300">
          {(clusterError as Error)?.message || "Failed to fetch clusters."}
        </div>
      )}

      {hasFetchedClusters && !isLoadingClusters && !isClusterError && (
        <div className="rounded-xl border border-slate-200 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
          <h2 className="text-base font-semibold text-slate-800 dark:text-slate-200">
            Clusters
          </h2>

          {clusterData?.clusters?.length ? (
            <div className="mt-3 space-y-3">
              {clusterData.clusters.map((cluster, index) => (
                <ClusterCard
                  key={cluster.cluster_id}
                  cluster={cluster}
                  clusterLabel={`Cluster #${index + 1}`}
                  memberNames={cluster.members.map(
                    (documentId) =>
                      documentIdToStudentName.get(documentId) ||
                      "Unknown student"
                  )}
                />
              ))}
            </div>
          ) : (
            <p className="mt-2 text-sm text-slate-500 dark:text-slate-400">
              🎉 No suspicious similarity clusters found
            </p>
          )}
        </div>
      )}

      {/* ============================================ */}
      {/* SEARCH AND FILTERS */}
      {/* ============================================ */}

      <div className="flex flex-col items-center justify-between gap-4 md:flex-row">

        <div className="relative w-full md:w-80">

          <Search className="absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-slate-400" />

          <input
            type="text"
            placeholder="Search student name..."
            className="w-full rounded-xl border border-slate-200 bg-white py-2 pl-10 pr-4 text-sm transition-all focus:outline-none focus:ring-2 focus:ring-blue-500 dark:border-slate-800 dark:bg-slate-900"
            value={searchTerm}
            onChange={(e) => setSearchTerm(e.target.value)}
          />

        </div>

        <div className="flex w-full items-center gap-2 rounded-xl bg-slate-100 p-1 dark:bg-slate-800 md:w-auto">

          {[
            { value: "all", label: "All" },
            { value: "submitted", label: "Submitted" },
            { value: "missing", label: "Missing" },
          ].map((filter) => (
            <button
              key={filter.value}
              onClick={() => setStatusFilter(filter.value)}
              className={`flex-1 rounded-lg px-4 py-1.5 text-xs font-bold transition-all md:flex-none ${
                statusFilter === filter.value
                  ? "bg-white text-blue-600 shadow-sm dark:bg-slate-700"
                  : "text-slate-500 hover:text-slate-700 dark:text-slate-400"
              }`}
            >
              {filter.label}
            </button>
          ))}

        </div>

      </div>

      {/* ============================================ */}
      {/* STUDENT SUBMISSIONS */}
      {/* ============================================ */}

      <div className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-900">

        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 bg-slate-50/50 px-6 py-4 dark:border-slate-800 dark:bg-slate-800/20">

          <h2 className="text-sm font-bold uppercase tracking-wider text-slate-900 dark:text-white">
            Student Submissions
          </h2>

          <div className="hidden items-center gap-4 text-[10px] font-bold uppercase text-slate-400 sm:flex">

            <span className="flex items-center gap-1">
              <CheckCircle2 className="h-3 w-3 text-green-500" />
              Submitted
            </span>

            <span className="flex items-center gap-1">
              <Clock className="h-3 w-3 text-blue-500" />
              Processing
            </span>

            <span className="flex items-center gap-1">
              <AlertCircle className="h-3 w-3 text-slate-300" />
              Not Submitted
            </span>

          </div>

        </div>

        <div className="divide-y divide-slate-100 dark:divide-slate-800">

          {mergedSubmissions.length === 0 ? (
            <div className="flex flex-col items-center justify-center py-20 text-center">

              <div className="mb-4 rounded-full bg-slate-50 p-4 dark:bg-slate-800">
                <FileStack className="h-12 w-12 text-slate-300" />
              </div>

              <h3 className="text-base font-bold text-slate-900 dark:text-white">
                No results found
              </h3>

              <p className="mt-1 text-sm text-slate-500">
                Try adjusting your search or filter to see more students.
              </p>

            </div>
          ) : (
            <div className="px-1">

              {mergedSubmissions.map((submission) => (
                <div
                  key={submission.studentId}
                  className="px-5 transition-colors hover:bg-slate-50/50 dark:hover:bg-slate-800/30"
                >
                  <SubmissionRow submission={submission} />
                </div>
              ))}

            </div>
          )}

        </div>

      </div>

    </div>
  );
}
