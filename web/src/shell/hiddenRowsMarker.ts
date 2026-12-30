import type { Conversation } from "@/hooks/useConversations";
import { withUnreadState, type SessionState } from "@/hooks/useSessionState";
import { isConversationUnseen } from "@/hooks/useUnseenConversations";
import { showsUnreadFor } from "@/lib/sessionMute";

/**
 * The most actionable state across rows a list hides, such as a collapsed project's sessions:
 * the badge its header or Show more row carries for them.
 */
export function hiddenRowsMarkerState(
  conversations: Conversation[],
  states: readonly (SessionState | null)[],
  startingConversationId: string | null,
  /** Whether a row shows its unread dot; by default, when it has unseen messages. */
  showsUnread: (conversation: Conversation, index: number) => boolean = (c) =>
    showsUnreadFor(c, isConversationUnseen(c.id, c.updated_at, c.status)),
): SessionState | null {
  let awaiting = 0;
  let questions = 0;
  let terminalReason: string | undefined;
  let running = false;
  let starting = false;
  let background = false;
  let error = false;
  let disconnected = false;
  let unseen = false;
  for (const [i, c] of conversations.entries()) {
    const state = withUnreadState(states[i], showsUnread(c, i));
    if (state?.kind === "awaiting") {
      awaiting += state.count;
      questions += state.questions ?? 0;
      terminalReason ??= state.terminalReason;
    } else if (state?.kind === "running" && !state.background) {
      running = true;
    } else if (state?.kind === "starting" || c.id === startingConversationId) {
      starting = true;
    } else if (state?.kind === "running") {
      background = true;
    } else if (state?.kind === "error") {
      error = true;
    } else if (state?.kind === "disconnected") {
      disconnected = true;
    } else if (state?.kind === "unseen") {
      unseen = true;
    }
  }
  if (awaiting > 0) {
    return { kind: "awaiting", count: awaiting, ...(questions > 0 ? { questions } : {}) };
  }
  if (terminalReason) return { kind: "awaiting", count: 0, terminalReason };
  if (running) return { kind: "running" };
  if (starting) return { kind: "starting" };
  if (background) return { kind: "running", background: true };
  if (error) return { kind: "error" };
  if (disconnected) return { kind: "disconnected" };
  if (unseen) return { kind: "unseen" };
  return null;
}
