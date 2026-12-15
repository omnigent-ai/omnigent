// Pure helpers for the Inbox page (`/inbox`): turn session rows,
// their snapshot `pending_elicitations` payloads, and their read-state
// into render-ready items. Kept free of React/store imports so the
// assembly logic is unit-testable in isolation.

import type { Comment } from "@/hooks/useComments";
import type { Conversation } from "@/hooks/useConversations";
import type { ElicitationRequest } from "./events";
import { parseEvent } from "./sse";
import { isConversationMuted, showsUnreadFor } from "./sessionMute";

/** One pending approval prompt, paired with the session that owns it. */
export interface InboxItem {
  /**
   * Sidebar row of the session whose snapshot carried the prompt —
   * the "Open session" target. Kept whole (rather than plucked
   * fields) so the page can derive display labels with the same
   * `sidebarNav` helpers the sidebar uses (e.g. the claude-native
   * wrapper label "Claude Code" instead of the raw agent name).
   */
  row: Conversation;
  /**
   * Session that owns the parked elicitation Future — the resolve POST
   * target. Differs from `row.id` when the server mirrors a child
   * (sub-agent) prompt into its parent's snapshot.
   */
  resolveSessionId: string;
  elicitation: ElicitationRequest;
}

/** A session row joined with its snapshot's raw pending-elicitation events. */
export interface InboxSource {
  row: Conversation;
  /** Raw `response.elicitation_request` event dicts from `Session.pendingElicitations`. */
  pendingElicitations: Record<string, unknown>[];
}

/**
 * Flatten session snapshots into a deduped, newest-first inbox list.
 *
 * Parses each raw event with the same `parseEvent` the chat snapshot
 * replay uses (malformed events are dropped, matching that path).
 * Dedupes by elicitation id — a child session's prompt is mirrored
 * into ancestor snapshots, so the same elicitation can arrive under
 * several rows; the first (newest row) occurrence wins.
 */
export function collectInboxItems(sources: InboxSource[]): InboxItem[] {
  const items: InboxItem[] = [];
  const seen = new Set<string>();
  const newestFirst = [...sources].sort((a, b) => b.row.updated_at - a.row.updated_at);
  for (const { row, pendingElicitations } of newestFirst) {
    for (const raw of pendingElicitations) {
      const evt = parseEvent("response.elicitation_request", raw);
      if (evt === null || evt.type !== "elicitation_request") continue;
      if (seen.has(evt.elicitationId)) continue;
      seen.add(evt.elicitationId);
      items.push({
        row,
        resolveSessionId: evt.targetSessionId ?? row.id,
        elicitation: evt,
      });
    }
  }
  return items;
}

/** A session whose agent output the viewer hasn't opened yet (the sidebar's unread dot). */
export interface UnreadInboxItem {
  row: Conversation;
  /** `"error"` when the unseen turn failed, otherwise `"done"`. */
  kind: "done" | "error";
}

/**
 * Collect sessions with unseen agent output, newest first.
 *
 * `isUnseen` is the sidebar dot's predicate (injected to keep this module
 * free of the read-state store), so both surfaces agree on what's unread.
 * Rows with pending approvals are skipped — they're already listed as
 * approval items, and one session shouldn't appear twice. Muted sessions are
 * skipped too, matching their hidden sidebar dot; their approvals still list.
 * `skipSessionIds` names sessions another card already lists, such as an
 * interrupted run.
 */
export function collectUnreadInboxItems(
  rows: Conversation[],
  isUnseen: (id: string, updatedAt: number, status: string | undefined) => boolean,
  skipSessionIds: ReadonlySet<string> = new Set(),
): UnreadInboxItem[] {
  return rows
    .filter(
      (row) =>
        !row.archived &&
        !skipSessionIds.has(row.id) &&
        (row.pending_elicitations_count ?? 0) === 0 &&
        showsUnreadFor(row, isUnseen(row.id, row.updated_at, row.status)),
    )
    .sort((a, b) => b.updated_at - a.updated_at)
    .map((row) => ({ row, kind: row.status === "failed" ? "error" : "done" }));
}

/** Server-owned label: epoch seconds when a host or runner disconnect interrupted the run. */
export const RUN_INTERRUPTED_AT_LABEL_KEY = "omnigent.run_interrupted_at";

/**
 * What Resume sends. Mirrors the server's automatic-recovery prompt
 * (`omnigent/session_recovery.py`), so the chat hides it as it does an automatic resume.
 */
export const RESUME_INTERRUPTED_RUN_PROMPT =
  "[System: session resumed]\n" +
  "Your runner was interrupted while this task was active. " +
  "Continue the existing task from its current state. " +
  "Check any interrupted operation's outcome before repeating it.";

/** A session whose run a host or runner disconnect stopped before it finished. */
export interface InterruptedRunItem {
  row: Conversation;
  /** Epoch seconds of the interruption, from {@link RUN_INTERRUPTED_AT_LABEL_KEY}. */
  interruptedAt: number;
}

/** The dismissal key for one interruption, so a later one shows again. */
export function interruptedRunKey(item: InterruptedRunItem): string {
  return `${item.row.id}:${item.interruptedAt}`;
}

/**
 * Collect interrupted runs the viewer hasn't dismissed, newest first.
 *
 * Only top-level sessions qualify: a sub-agent's run resumes through its parent.
 * A running session is already continuing, and a session with pending approvals
 * is listed as an approval, so both are skipped. Muted sessions are skipped like
 * their unread cards.
 */
export function collectInterruptedRunItems(
  rows: Conversation[],
  dismissed: ReadonlySet<string>,
): InterruptedRunItem[] {
  const items: InterruptedRunItem[] = [];
  for (const row of rows) {
    const interruptedAt = Number(row.labels?.[RUN_INTERRUPTED_AT_LABEL_KEY]);
    if (!Number.isFinite(interruptedAt) || interruptedAt <= 0) continue;
    if (row.archived || row.parent_session_id || row.status === "running") continue;
    if ((row.pending_elicitations_count ?? 0) > 0 || isConversationMuted(row)) continue;
    const item = { row, interruptedAt };
    if (!dismissed.has(interruptedRunKey(item))) items.push(item);
  }
  return items.sort((a, b) => b.interruptedAt - a.interruptedAt);
}

/** One unseen file comment, paired with the session that owns it. */
export interface CommentInboxItem {
  /** Sidebar row of the session the comment belongs to (see `InboxItem.row`). */
  row: Conversation;
  comment: Comment;
}

/** A session row joined with its fetched comments. */
export interface CommentInboxSource {
  row: Conversation;
  comments: Comment[];
}

/**
 * Flatten per-session comment lists into the comment side of the
 * inbox: draft comments the viewer hasn't opened in the file browser
 * yet, newest first.
 *
 * - Addressed comments are excluded — they were resolved before the
 *   viewer got to them, so there's nothing left to look at.
 * - Only comments an identifiable *other* person left qualify: the inbox
 *   surfaces "comments other people left you", so a comment must have a
 *   `created_by` that isn't the viewer. This means a private / unshared
 *   session — where every comment is your own — contributes nothing, and
 *   single-user deployments (all comments unauthored) show an empty inbox
 *   rather than echoing your own comments back at you. A comment can only
 *   carry another user's `created_by` if that user had access, so this
 *   doubles as the "session is shared with someone" check without needing
 *   the grant list. Unauthored comments (single-user, or legacy
 *   pre-attribution) are dropped for the same reason — they can't be shown
 *   as someone else's.
 */
export function collectCommentInboxItems(
  sources: CommentInboxSource[],
  seenIds: ReadonlySet<string>,
  viewerId: string | null,
): CommentInboxItem[] {
  const items: CommentInboxItem[] = [];
  for (const { row, comments } of sources) {
    for (const comment of comments) {
      if (comment.status !== "draft") continue;
      if (seenIds.has(comment.id)) continue;
      if (comment.created_by === null) continue;
      if (comment.created_by === viewerId) continue;
      items.push({ row, comment });
    }
  }
  // created_at is whole seconds, so same-second comments tie-break on
  // updated_at (microseconds, set at creation) for a stable order.
  items.sort(
    (a, b) =>
      b.comment.created_at - a.comment.created_at || b.comment.updated_at - a.comment.updated_at,
  );
  return items;
}

/**
 * Total outstanding approval prompts across loaded session rows —
 * powers the sidebar Inbox badge. Archived rows are excluded to
 * match what the Inbox page itself lists.
 */
export function sumPendingApprovals(rows: Conversation[]): number {
  let total = 0;
  for (const row of rows) {
    if (row.archived) continue;
    total += row.pending_elicitations_count ?? 0;
  }
  return total;
}

/** Recency bucket the Inbox lists an item under. */
export type InboxTimeGroup = "Just now" | "Earlier today" | "Yesterday" | "This week" | "Older";

const JUST_NOW_MS = 5 * 60_000;

/**
 * Bucket an item's timestamp by recency. Day boundaries are local calendar
 * days, so "Yesterday" means the previous date, not "24–48 hours ago".
 *
 * :param atSeconds: Item timestamp in epoch seconds.
 * :param now: Reference time (defaults to the current time).
 */
export function inboxTimeGroup(atSeconds: number, now: Date = new Date()): InboxTimeGroup {
  const atMs = atSeconds * 1000;
  if (now.getTime() - atMs < JUST_NOW_MS) return "Just now";
  const y = now.getFullYear();
  const m = now.getMonth();
  const d = now.getDate();
  if (atMs >= new Date(y, m, d).getTime()) return "Earlier today";
  if (atMs >= new Date(y, m, d - 1).getTime()) return "Yesterday";
  if (atMs >= new Date(y, m, d - 6).getTime()) return "This week";
  return "Older";
}

/**
 * Sort entries newest first and split them into recency groups, in order.
 * The sort is stable, so equal timestamps keep their input order.
 */
export function groupInboxEntries<T extends { at: number }>(
  entries: T[],
  now: Date = new Date(),
): { label: InboxTimeGroup; entries: T[] }[] {
  const groups: { label: InboxTimeGroup; entries: T[] }[] = [];
  for (const entry of [...entries].sort((a, b) => b.at - a.at)) {
    const label = inboxTimeGroup(entry.at, now);
    const last = groups.at(-1);
    if (last?.label === label) last.entries.push(entry);
    else groups.push({ label, entries: [entry] });
  }
  return groups;
}
