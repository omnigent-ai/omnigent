import { QueryClientContext, useQuery } from "@tanstack/react-query";
import { useContext } from "react";
import { sessionQueryOptions } from "@/hooks/useSession";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { getSessionSlim } from "@/lib/sessionsApi";
import type { SessionQueueStats, UtilizationState } from "@/lib/types";
import { cn } from "@/lib/utils";

/** The window the server measures busyness over. */
const WINDOW_S = 600;
/** How often an open chat re-reads its agent's busyness. */
const REFRESH_MS = 60_000;

const TONE: Record<UtilizationState, string> = {
  idle: "text-muted-foreground",
  ok: "text-success",
  busy: "text-warning",
  over: "text-destructive",
};

/** Whole minutes for the hover line, never "0" for time that did pass. */
function minutes(seconds: number): string {
  const whole = Math.max(1, Math.round(seconds / 60));
  return whole === 1 ? "1 minute" : `${whole} minutes`;
}

/** The ring's fill (0 to 1) and the hover line for the agent's last 10 minutes. */
export function utilizationSummary(stats: SessionQueueStats): {
  state: UtilizationState;
  fill: number;
  label: string;
} | null {
  const state = stats.utilizationState;
  if (!state) return null;
  const busy = stats.busy5mS ?? 0;
  if (state === "idle" || (busy <= 0 && state !== "over")) {
    return { state: "idle", fill: 0, label: "Idle: no tasks in the last 10 minutes" };
  }
  // The fill is always the share of time working; red only adds how long messages waited.
  const fill = Math.min(busy / WINDOW_S, 1);
  const utilized = `${Math.round(fill * 100)}% utilized (running tasks for ${minutes(busy)} of the last ${WINDOW_S / 60})`;
  if (state === "over") {
    const waited = stats.queuedForS;
    const behind =
      waited == null
        ? "Falling behind"
        : `Falling behind: messages have waited ${minutes(waited)} without a break`;
    return { state, fill, label: `${behind}. ${utilized}` };
  }
  return { state, fill, label: utilized };
}

/**
 * How busy a session's agent has been: a small ring that fills with its share of the last
 * 10 minutes spent working, grey when idle, green under 75%, yellow from 75% and red once
 * messages have waited 10 minutes without a break while it works. Hidden when the server
 * keeps no record of the session.
 */
export function SessionUtilizationRing(props: { sessionId: string; className?: string }) {
  // Headers rendered outside the app's query client (some tests) simply leave it out.
  if (!useContext(QueryClientContext)) return null;
  return <RingFromSessionRead {...props} />;
}

/** Waits for the chat's own session read, so opening a chat costs no extra request. */
function RingFromSessionRead({ sessionId, className }: { sessionId: string; className?: string }) {
  const session = useQuery({ ...sessionQueryOptions(sessionId), enabled: false });
  if (!session.data) return null;
  return (
    <RefreshingRing
      key={sessionId}
      sessionId={sessionId}
      seed={session.data.queueStats ?? null}
      seedAt={session.dataUpdatedAt}
      className={className}
    />
  );
}

function RefreshingRing({
  sessionId,
  seed,
  seedAt,
  className,
}: {
  sessionId: string;
  seed: SessionQueueStats | null;
  seedAt: number;
  className?: string;
}) {
  // Starts from the chat's read, then re-reads the numbers once a minute while it's open.
  const stats = useQuery({
    queryKey: ["session-utilization", sessionId] as const,
    queryFn: async ({ signal }) => (await getSessionSlim(sessionId, { signal })).queueStats ?? null,
    initialData: seed,
    initialDataUpdatedAt: seedAt,
    staleTime: REFRESH_MS - 5_000,
    refetchInterval: REFRESH_MS,
    retry: false,
  }).data;
  const summary = stats ? utilizationSummary(stats) : null;
  if (!summary) return null;
  const radius = 6;
  const circumference = 2 * Math.PI * radius;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          role="img"
          aria-label={summary.label}
          data-testid="session-utilization"
          data-state={summary.state}
          className={cn("inline-flex size-7 shrink-0 items-center justify-center", className)}
        >
          <svg viewBox="0 0 16 16" className={cn("size-4", TONE[summary.state])} aria-hidden>
            <circle
              cx="8"
              cy="8"
              r={radius}
              fill="none"
              stroke="currentColor"
              strokeOpacity={0.25}
              strokeWidth="2.5"
            />
            {summary.fill > 0 && (
              <circle
                cx="8"
                cy="8"
                r={radius}
                fill="none"
                stroke="currentColor"
                strokeWidth="2.5"
                strokeLinecap={summary.fill < 1 ? "round" : "butt"}
                strokeDasharray={`${summary.fill * circumference} ${circumference}`}
                transform="rotate(-90 8 8)"
              />
            )}
          </svg>
        </span>
      </TooltipTrigger>
      <TooltipContent side="bottom">{summary.label}</TooltipContent>
    </Tooltip>
  );
}
