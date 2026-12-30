// Per-row state derivation for the sidebar badge.
// Priority: awaiting (web prompts, then terminal prompts) > running > disconnected
// > error > unread (`withUnreadState`) > background work > no badge.
//
// Liveness (runner / host reachability) is no longer a sidebar state:
// it surfaces in the open-session view (see `useSessionLiveness`), so the
// sidebar no longer renders a "disconnected" badge and `getSessionState`
// no longer reads runner liveness.
//
// Errors are independent of read state and use live activity, server labels,
// and the failed lifecycle status.

import type { Conversation } from "@/hooks/useConversations";
import { latestErrorFromLabels, type LatestSessionError } from "@/lib/sessionError";

export type SessionState =
  // `terminalReason`: no web card; the agent is parked on a prompt in its terminal.
  // `questions`: how many of `count` wait in the Inbox, holding no turn open.
  | { kind: "awaiting"; count: number; terminalReason?: string; questions?: number }
  // `background`: the turn ended but work outlives it (a background shell or a Codex goal).
  | { kind: "running"; background?: true }
  | { kind: "error" }
  | { kind: "disconnected" }
  | { kind: "unseen" }
  // The open session's launch/relaunch window — a send in flight or the PTY
  // being created before the server confirms `running`. Not derivable from a
  // conversation row (it reads the chat store), so `getSessionState` never
  // returns it; the sidebar row folds it in for the bound session only.
  | { kind: "starting" };

export function getSessionState(
  conversation:
    | Pick<
        Conversation,
        | "status"
        | "pending_elicitations_count"
        | "background_work_running"
        | "blocked_on"
        | "open_question_count"
      >
    | undefined
    | null,
  latestError: LatestSessionError | null = null,
): SessionState | null {
  const questions = conversation?.open_question_count ?? 0;
  const pending = (conversation?.pending_elicitations_count ?? 0) + questions;
  if (pending > 0) {
    return { kind: "awaiting", count: pending, ...(questions > 0 ? { questions } : {}) };
  }
  if (conversation?.status === "running" && conversation.blocked_on) {
    return { kind: "awaiting", count: 0, terminalReason: conversation.blocked_on };
  }
  if (conversation?.status === "running") return { kind: "running" };
  if (latestError === "disconnected") return { kind: "disconnected" };
  const failed = conversation?.status === "failed" || latestError === "error";
  if (failed && latestError !== "recovered_disconnect") return { kind: "error" };
  if (conversation?.background_work_running) return { kind: "running", background: true };
  return null;
}

export function rowSessionState(row: Conversation): SessionState | null {
  return getSessionState(row, latestErrorFromLabels(row.labels, row.host_online));
}

/**
 * Folds unread output into a derived state. Only background work yields to the
 * dot, so an ended turn's new output shows until it is seen.
 */
export function withUnreadState(state: SessionState | null, unread: boolean): SessionState | null {
  if (!unread) return state;
  if (state === null || (state.kind === "running" && state.background)) return { kind: "unseen" };
  return state;
}

/**
 * Whether archiving would interrupt the agent: a turn is running or waiting on
 * an approval, or background work outlives the last turn.
 */
export function isSessionWorking(
  conversation: Pick<
    Conversation,
    "status" | "pending_elicitations_count" | "background_work_running"
  >,
): boolean {
  return (
    conversation.status === "running" ||
    (conversation.pending_elicitations_count ?? 0) > 0 ||
    conversation.background_work_running === true
  );
}
