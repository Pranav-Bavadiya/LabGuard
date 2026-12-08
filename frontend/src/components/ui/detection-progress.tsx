"use client";

import { useState, useEffect } from "react";
import { Loader2 } from "lucide-react";
import { parseServerDate } from "@/features/teacher/api";
import { INTEGRITY_QUOTES } from "@/lib/integrity-quotes";

interface DetectionProgressProps {
  status?: string | null;
  createdAt?: string | null;
  // Part 9.3: when present, drives the 0%-90% progress bar. ``startedAt``
  // falls back to ``createdAt`` when the backend hasn't set it yet (e.g.
  // the job is still in the "starting" stage).
  startedAt?: string | null;
  estimatedSeconds?: number | null;
  // Backend pipeline stage ("loading" | "processing" | ...). Optional; only
  // used to make the label more specific.
  stage?: string | null;
}

const SIX_HOURS_MS = 6 * 60 * 60 * 1000;

// The bar is visible from the very first render, even when the backend has
// not (yet) sent ``estimated_seconds``. In that case it eases from
// MIN_VISIBLE_PERCENT up to FALLBACK_CAP_PERCENT over FALLBACK_RAMP_SECONDS
// and then HOLDS there. Once an estimate arrives the bar keeps moving
// (never backwards) towards 90%, and only a backend "completed" status
// takes it to 100%.
const MIN_VISIBLE_PERCENT = 1;
const FALLBACK_CAP_PERCENT = 30;
const FALLBACK_RAMP_SECONDS = 10;

export function DetectionProgress({
  status,
  createdAt,
  startedAt,
  estimatedSeconds,
  stage,
}: DetectionProgressProps) {
  const [localStart] = useState(() => Date.now());
  const [now, setNow] = useState(() => Date.now());
  // Random starting quote, chosen once (lazy init avoids a setState-in-effect).
  const [quoteIndex, setQuoteIndex] = useState(() =>
    INTEGRITY_QUOTES.length > 0
      ? Math.floor(Math.random() * INTEGRITY_QUOTES.length)
      : 0
  );

  useEffect(() => {
    const timer = setInterval(() => {
      setNow(Date.now());
    }, 1000);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    if (INTEGRITY_QUOTES.length === 0) return;

    const quoteInterval = setInterval(() => {
      setQuoteIndex((prev) => (prev + 1) % INTEGRITY_QUOTES.length);
    }, 5000);

    return () => clearInterval(quoteInterval);
  }, []);

  // Use whichever start is EARLIER: the moment this card appeared, or the
  // server's job start (e.g. after a page refresh the server time is older).
  // Taking the earlier one keeps elapsed time -- and so the bar -- from ever
  // jumping backwards when the job record arrives a moment after the click.
  const serverTime = parseServerDate(startedAt ?? createdAt)?.getTime();
  const serverTimeUsable =
    serverTime !== undefined && serverTime <= now && now - serverTime <= SIX_HOURS_MS;
  const startMs = serverTimeUsable ? Math.min(localStart, serverTime) : localStart;

  const elapsedSec = Math.max(0, Math.floor((now - startMs) / 1000));
  const mins = Math.floor(elapsedSec / 60);
  const secs = elapsedSec % 60;
  const formattedTime = `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;

  const isStarting = (status ?? "").toLowerCase() === "starting";
  const isCompleted = (status ?? "").toLowerCase() === "completed";
  const stageLower = (stage ?? "").toLowerCase();
  const statusText = isStarting
    ? "Starting the plagiarism check..."
    : stageLower === "loading"
      ? "Loading submissions..."
      : "Analysing submissions...";

  // Part 9.3: animate 0% -> 90% uniformly over ``estimatedSeconds``, hold
  // at 90% if processing takes longer than estimated, and jump to 100%
  // ONLY when the backend confirms actual completion -- never from
  // elapsed time alone.
  let percent: number;
  if (isCompleted) {
    percent = 100;
  } else {
    // Fallback ramp: works with no backend estimate at all, holds at 30%.
    const fallbackPercent = Math.min(
      FALLBACK_CAP_PERCENT,
      MIN_VISIBLE_PERCENT +
        (elapsedSec / FALLBACK_RAMP_SECONDS) * (FALLBACK_CAP_PERCENT - MIN_VISIBLE_PERCENT)
    );
    // Estimate-driven progress, only once the backend provides an estimate.
    const estimatePercent =
      estimatedSeconds && estimatedSeconds > 0
        ? Math.min(90, (elapsedSec / estimatedSeconds) * 90)
        : 0;
    // max() => the bar never drops when the estimate shows up late.
    percent = Math.max(fallbackPercent, estimatePercent);
  }

  const currentQuote = INTEGRITY_QUOTES[quoteIndex] ?? INTEGRITY_QUOTES[0];

  return (
    <div className="rounded-xl border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-800 dark:bg-slate-900">
      <div className="flex flex-col gap-4">
        <div
          role="status"
          className="flex flex-col sm:flex-row sm:items-center justify-between gap-3"
        >
          <div className="flex items-center gap-3">
            <Loader2 className="h-5 w-5 animate-spin text-blue-600 motion-reduce:animate-none dark:text-blue-400 shrink-0" />
            <span className="text-lg font-semibold text-slate-900 dark:text-white">
              {statusText}
            </span>
          </div>
          <span className="text-sm font-medium tabular-nums text-slate-500 dark:text-slate-400">
            Elapsed: {formattedTime}
          </span>
        </div>

        <div className="w-full">
          <div
            role="progressbar"
            aria-label="Plagiarism detection progress"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(percent)}
            className="h-2 w-full overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800"
          >
            <div
              className="h-full rounded-full bg-blue-600 dark:bg-blue-400 transition-[width] duration-1000 ease-linear motion-reduce:transition-none"
              style={{ width: `${percent}%` }}
            />
          </div>
          <p className="mt-1 text-right text-xs font-medium tabular-nums text-slate-500 dark:text-slate-400">
            {Math.round(percent)}%
          </p>
        </div>

        {elapsedSec >= 180 && (
          <p className="text-xs text-amber-700 bg-amber-50 dark:bg-amber-950/30 dark:text-amber-300 border border-amber-200 dark:border-amber-900/40 rounded-lg p-3">
            Still working. Larger classes take longer. You can leave this page and come back to this assignment; the result will open when it is ready.
          </p>
        )}

        <div
          aria-live="off"
          className="border-t border-slate-100 dark:border-slate-800 pt-3"
        >
          <p className="text-[11px] font-bold uppercase tracking-wider text-slate-400 dark:text-slate-500 mb-1">
            Integrity tip
          </p>
          <p
            key={quoteIndex}
            className="italic text-sm text-slate-600 dark:text-slate-300 transition-opacity duration-500 motion-reduce:transition-none"
          >
            &ldquo;{currentQuote}&rdquo;
          </p>
        </div>
      </div>
    </div>
  );
}

export default DetectionProgress;
