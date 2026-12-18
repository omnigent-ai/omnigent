// One resume per session, shared by every surface that offers it: the composer's
// host badge, the terminal, Files, Changes, Pull Requests, and ⌘K. It outlives the
// view that started it, so switching sessions or panels doesn't drop the attempt.

import { useEffect } from "react";
import { toast } from "sonner";
import { create } from "zustand";

import { useSessionHostOnline } from "@/hooks/RunnerHealthProvider";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import {
  onHostHealth,
  onRunnerHealthPolled,
  readHostHealth,
  refreshRunnerHealth,
  type SessionLiveness,
} from "@/hooks/useRunnerHealth";
import {
  isSandboxResumeActive,
  reduceSandboxResume,
  type SandboxResumeEvent,
  type SandboxResumeState,
} from "@/lib/sandboxResume";
import { retrySession } from "@/lib/sessionsApi";
import type { SandboxStatus } from "@/lib/types";
import { conversationRegistry } from "@/store/conversationRegistry";

/** How often a running resume checks its time limits. */
export const SANDBOX_RESUME_TICK_MS = 5_000;

interface SandboxResumeStore {
  bySession: Record<string, SandboxResumeState>;
  /** When each session's last resume saw its host come online, for views that reconnect after it. */
  resumedAt: Record<string, number>;
}

export const useSandboxResumeStore = create<SandboxResumeStore>(() => ({
  bySession: {},
  resumedAt: {},
}));

let ticker: ReturnType<typeof setInterval> | null = null;
let stopHealthFeeds: (() => void)[] = [];
// Outlives each session's state, so a request whose state was cleared can't match a later attempt.
let lastAttempt = 0;
// How many mounted observers report each session's host and launch.
const watchers = new Map<string, number>();

// Only the interval's polls count, since a refresh or dialog's extra polls could use them up in seconds.
function countOfflinePolls(
  liveness: ReadonlyMap<string, SessionLiveness>,
  scheduled: boolean,
): void {
  if (!scheduled) return;
  for (const sessionId of Object.keys(useSandboxResumeStore.getState().bySession)) {
    const polled = liveness.get(sessionId);
    if (watchers.has(sessionId) && polled && polled.host_online !== true) {
      dispatch(sessionId, { type: "offline_poll" });
    }
  }
}

function syncTicker(): void {
  const running = Object.values(useSandboxResumeStore.getState().bySession).some(
    isSandboxResumeActive,
  );
  if (running && ticker === null) {
    ticker = setInterval(() => {
      for (const sessionId of Object.keys(useSandboxResumeStore.getState().bySession)) {
        dispatch(sessionId, { type: "tick", now: Date.now(), watched: watchers.has(sessionId) });
      }
    }, SANDBOX_RESUME_TICK_MS);
    // The app's host map ends a resume wherever the user is, and its polls count offline reads.
    stopHealthFeeds = [
      onHostHealth(observeSandboxHostHealth),
      onRunnerHealthPolled(countOfflinePolls),
    ];
  } else if (!running && ticker !== null) {
    clearInterval(ticker);
    ticker = null;
    for (const stop of stopHealthFeeds) stop();
    stopHealthFeeds = [];
  }
}

function dispatch(sessionId: string, event: SandboxResumeEvent): void {
  const { bySession, resumedAt } = useSandboxResumeStore.getState();
  const previous = bySession[sessionId];
  const next = reduceSandboxResume(previous, event);
  if (next === previous) return;
  const { [sessionId]: _previous, ...rest } = bySession;
  useSandboxResumeStore.setState({
    bySession: next ? { ...rest, [sessionId]: next } : rest,
    // A host back after a running or failed resume (a timed-out request can
    // still bring it up) tells every pane to redial; nothing restarts the agent.
    resumedAt:
      event.type === "host_online" && previous !== undefined && next === undefined
        ? { ...resumedAt, [sessionId]: Date.now() }
        : resumedAt,
  });
  syncTicker();
  if (next?.phase === "failed" && previous?.phase !== "failed") {
    // The failure also shows on the surface the user resumed from; the toast
    // covers a resume started from ⌘K or a panel that has since closed.
    toast.error(next.message, {
      id: `sandbox-resume:${sessionId}`,
      action: { label: "Retry", onClick: () => void resumeSandbox(sessionId) },
    });
  }
  if (isSandboxResumeActive(next) || next === undefined) {
    toast.dismiss(`sandbox-resume:${sessionId}`);
  }
}

// Every session's launch stage, open or in a grid cell, comes from its registry entry, so a
// resume never switches source mid-attempt; the chat store only mirrors the open one's.
function launchFor(sessionId: string): SandboxStatus | null {
  return conversationRegistry.peek(sessionId)?.getState().sandboxStatus ?? null;
}

// Each session's resume request while it is out, so a joining caller waits for its answer.
const pendingRequests = new Map<string, Promise<void>>();

/**
 * Resume `sessionId`'s sandbox. The server starts it and the agent, as it does
 * for a message. A second call while one is running joins it, and settles when
 * that request answers.
 */
export function resumeSandbox(sessionId: string): Promise<void> {
  if (isSandboxResumeActive(useSandboxResumeStore.getState().bySession[sessionId])) {
    return pendingRequests.get(sessionId) ?? Promise.resolve();
  }
  const request = requestResume(sessionId).finally(() => {
    if (pendingRequests.get(sessionId) === request) pendingRequests.delete(sessionId);
  });
  pendingRequests.set(sessionId, request);
  return request;
}

async function requestResume(sessionId: string): Promise<void> {
  const attempt = ++lastAttempt;
  dispatch(sessionId, { type: "start", attempt, now: Date.now(), launch: launchFor(sessionId) });
  try {
    await retrySession(sessionId);
    const current = useSandboxResumeStore.getState().bySession[sessionId];
    dispatch(sessionId, { type: "request_succeeded", attempt, now: Date.now() });
    if (current?.phase === "requesting" && current.attempt === attempt) {
      refreshRunnerHealth();
      // The answer is when liveness starts to count; one seen meanwhile may not change again.
      if (readHostHealth().get(sessionId) === true) dispatch(sessionId, { type: "host_online" });
    }
  } catch (error) {
    const reason = error instanceof Error && error.message ? error.message : undefined;
    dispatch(sessionId, {
      type: "request_failed",
      attempt,
      message: reason
        ? `Couldn't resume the sandbox: ${reason}`
        : "Couldn't resume the sandbox. Try again.",
      reason,
    });
  }
}

/**
 * Resume for a surface that shows its own failure, such as the terminal's Resume. It settles
 * when its attempt leaves `requesting`: it resolves once the server answers, and otherwise
 * rejects with why, such as the server's reason or a launch waiting on the user.
 */
export function resumeSandboxOrThrow(sessionId: string): Promise<void> {
  void resumeSandbox(sessionId);
  const attempt = useSandboxResumeStore.getState().bySession[sessionId]?.attempt;
  return new Promise((resolve, reject) => {
    const settle = (): boolean => {
      const state = useSandboxResumeStore.getState().bySession[sessionId];
      if (state?.phase === "requesting" && state.attempt === attempt) return false;
      if (state?.phase === "awaiting_online" && state.attempt === attempt) resolve();
      else if (state?.phase === "failed") reject(new Error(state.reason ?? state.message));
      // Cleared quietly: the launch waits on the user, as its banner says.
      else reject(new Error("The sandbox's launch is waiting for you."));
      return true;
    };
    if (settle()) return;
    const unsubscribe = useSandboxResumeStore.subscribe(() => {
      if (settle()) unsubscribe();
    });
  });
}

/** Report each session's host liveness; a host online ends its resume. */
export function observeSandboxHostHealth(hostOnline: ReadonlyMap<string, boolean | null>): void {
  for (const sessionId of Object.keys(useSandboxResumeStore.getState().bySession)) {
    if (hostOnline.get(sessionId) === true) dispatch(sessionId, { type: "host_online" });
  }
}

/** Report a session's launch stage. */
export function observeSandboxLaunch(sessionId: string | null, launch: SandboxStatus | null): void {
  if (sessionId === null || !(sessionId in useSandboxResumeStore.getState().bySession)) return;
  dispatch(sessionId, { type: "launch", launch, now: Date.now() });
}

/** Test seam: forget every resume and stop the clock. */
export function resetSandboxResumes(): void {
  pendingRequests.clear();
  useSandboxResumeStore.setState({ bySession: {}, resumedAt: {} });
  syncTicker();
}

/** The session's resume, or `undefined` while none is running or failed. */
export function useSandboxResumeState(
  sessionId: string | null | undefined,
): SandboxResumeState | undefined {
  return useSandboxResumeStore((state) => (sessionId ? state.bySession[sessionId] : undefined));
}

/** When the session's last resume brought its host online, or `undefined`. */
export function useSandboxResumedAt(sessionId: string | null | undefined): number | undefined {
  return useSandboxResumeStore((state) => (sessionId ? state.resumedAt[sessionId] : undefined));
}

/**
 * Feed a session's resume its host liveness and launch stage. Every surface that offers
 * Resume mounts it, through `useSandboxResume`, as do Reconnect host and grid cells.
 */
export function useSandboxResumeObserver(sessionId: string | null | undefined): void {
  useEffect(() => {
    if (!sessionId) return;
    watchers.set(sessionId, (watchers.get(sessionId) ?? 0) + 1);
    return () => {
      const count = (watchers.get(sessionId) ?? 1) - 1;
      if (count > 0) watchers.set(sessionId, count);
      else watchers.delete(sessionId);
    };
  }, [sessionId]);
  const hostOnline = useSessionHostOnline(sessionId ?? undefined);
  // Re-check when the resume moves on, since the host may already read online.
  const phase = useSandboxResumeStore((state) =>
    sessionId ? state.bySession[sessionId]?.phase : undefined,
  );
  useEffect(() => {
    if (sessionId && phase && hostOnline === true) {
      observeSandboxHostHealth(new Map([[sessionId, true]]));
    }
  }, [sessionId, phase, hostOnline]);
  const launch = useConversationEntryValue(sessionId ?? null, (state) => state.sandboxStatus);
  useEffect(() => {
    if (sessionId) observeSandboxLaunch(sessionId, launch);
  }, [sessionId, launch]);
}
