import { QueryClientContext, useQuery } from "@tanstack/react-query";
import { useContext } from "react";
import { sessionQueryOptions } from "@/hooks/useSession";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { getSessionSlim } from "@/lib/sessionsApi";
import type { SessionQueueStats, UtilizationState } from "@/lib/types";
import { cn } from "@/lib/utils";

/** The window the server measures busyness over. */
const WINDOW_S = 300;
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

/** The ring's fill (0 to 1) and the hover line for the agent's last 5 minutes. */
export function utilizationSummary(stats: SessionQueueStats): {
  state: UtilizationState;
  fill: number;
  label: string;
} | null {
  const state = stats.utilizationState;
  if (!state) return null;
  const busy = stats.busy5mS ?? 0;
  if (state === "idle" || busy <= 0) {
    return { state: "idle", fill: 0, label: "Idle: no tasks in the last 5 minutes" };
  }
  if (state === "over") {
    const waited = stats.queuedWhileBusy5mS ?? busy;
    return {
      state,
      fill: 1,
      label: `Over 100% utilized (working with messages waiting for ${minutes(waited)} of the last 5)`,
    };
  }
  const fill = Math.min(busy / WINDOW_S, 1);
  return {
    state,
    fill,
    label: `${Math.round(fill * 100)}% utilized (running tasks for ${minutes(busy)} of the last 5)`,
  };
}

/**
 * How busy a session's agent has been: a small ring that fills with its share of the last
 * 5 minutes spent working, grey when idle, green under 75%, yellow from 75% and red once
 * messages waited while it worked. Hidden when the server keeps no record of the session.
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
