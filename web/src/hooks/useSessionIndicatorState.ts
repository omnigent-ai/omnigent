// The status a session's sidebar row shows: waiting for the viewer, running, starting up, an
// error or a lost host, or new messages. Anywhere else that names the session can show the same.
import { useMemo } from "react";

import type { Conversation } from "@/hooks/useConversations";
import {
  idleStoppedGraceEndsAt,
  isSessionIdleStopped,
  markRunnerOnline,
} from "@/hooks/sessionIdleStopped";
import { useRenderWhenGraceEnds } from "@/hooks/useSessionLiveness";
import { useSessionBadgeStates } from "@/hooks/useSessionBadgeStates";
import { type SessionState, withUnreadState } from "@/hooks/useSessionState";
import { useConversationReadState } from "@/hooks/useUnseenConversations";
import { useHasSessionDraft } from "@/lib/sessionDrafts";
import { isConversationMuted, showsUnreadFor, useMutedProjects } from "@/lib/sessionMute";
import { useChatStore } from "@/store/chatStore";

export interface SessionIndicatorState {
  /** What the session's badge shows, or null for nothing. */
  sessionState: SessionState | null;
  /** Whether the session counts as unread: seen state, not muting. */
  unread: boolean;
  /** Whether the new-messages dot shows: unread and not muted. */
  hasUnseenMessages: boolean;
  isMuted: boolean;
  /** Whether the row reads as the muted session style because its agent stopped after being idle. */
  isIdleStopped: boolean;
}

/**
 * The session's status for its badge.
 *
 * @param conversation - The session's list row.
 * @param isActive - Whether the viewer is reading the session now, so its new messages are
 *   already seen unless the viewer marked it unread.
 */
export function useSessionIndicatorState(
  conversation: Conversation,
  isActive: boolean,
): SessionIndicatorState {
  // A write for another conversation leaves this primitive snapshot unchanged,
  // so useSyncExternalStore skips the heavy row render.
  const readState = useConversationReadState(
    conversation.id,
    conversation.updated_at,
    conversation.status,
  );
  // Explicit unread overrides active-row suppression; running turns remain
  // hidden through readState.unseen. Muting hides the dot without marking read.
  // Subscribes so a project's mute or unmute re-renders the row.
  useMutedProjects();
  const isMuted = isConversationMuted(conversation);
  const unread = readState.unseen && (!isActive || readState.explicitlyUnread);
  const hasUnseenMessages = showsUnreadFor(conversation, unread);
  // Approvals, turns and failures outrank the unread dot without clearing read
  // state; background work alone yields to it.
  const badgeConversations = useMemo(() => [conversation], [conversation]);
  const [derivedState] = useSessionBadgeStates(badgeConversations);
  const badgeState = withUnreadState(derivedState, hasUnseenMessages);
  // The bound session's launch/relaunch window: a send is in flight (local
  // status "streaming") or the runner is auto-creating the PTY
  // (`terminalPending`), but the server hasn't confirmed `running` yet — a
  // cold boot, or a send waking a disconnected runner. Without this the badge
  // shows nothing while the session is visibly "Starting up…" in the chat.
  // Only the bound (open) conversation has this store state; others read
  // false, and the server-derived states above win once they land.
  const isStartingUp = useChatStore(
    (s) => s.conversationId === conversation.id && (s.status === "streaming" || s.terminalPending),
  );
  // The open transcript can receive a foreground turn before the list row,
  // including turns sent from another window with no local send in flight.
  const foregroundActive = useChatStore(
    (s) => s.conversationId === conversation.id && s.sessionStatus === "running",
  );
  // A send waking the session shows its startup spinner over background work.
  let sessionState = badgeState;
  if (badgeState?.kind === "running" && badgeState.background && foregroundActive) {
    sessionState = { kind: "running" };
  } else if (
    isStartingUp &&
    badgeState?.kind !== "awaiting" &&
    (badgeState?.kind !== "running" || badgeState.background)
  ) {
    sessionState = { kind: "starting" };
  }
  // The agent stopped after being idle. Eligible only when no other state
  // claims the row, it isn't muted (already visually set apart, unread hidden),
  // and it has no draft: those all tell the more urgent story. The grace
  // expiry hook runs first and both reads share one clock sample: if
  // eligibility read the clock just before the deadline and the timer hook
  // just after, the row would get neither the dimming nor a pending update.
  const hasDraft = useHasSessionDraft(conversation.id);
  const now = Date.now();
  useRenderWhenGraceEnds(idleStoppedGraceEndsAt(conversation), 0, now);
  if (conversation.runner_online === true) markRunnerOnline(conversation.id);
  const isIdleStopped =
    sessionState === null && !isMuted && !hasDraft && isSessionIdleStopped(conversation, now);
  return { sessionState, unread, hasUnseenMessages, isMuted, isIdleStopped };
}
