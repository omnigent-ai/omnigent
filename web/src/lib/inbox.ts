// Pure helpers for the Inbox page (`/inbox`): turn session rows,
// their snapshot `pending_elicitations` payloads, and their read-state
// into render-ready items. Kept free of React/store imports so the
// assembly logic is unit-testable in isolation.

import type { Comment } from "@/hooks/useComments";
import type { Conversation } from "@/hooks/useConversations";
import type { ElicitationRequest } from "./events";
import { isOwnerLevel } from "./permissionsApi";
import { parseEvent } from "./sse";
import { showsUnreadFor } from "./sessionMute";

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
 * Collect sessions with unseen output that needs the viewer, newest first.
 *
 * `isUnseen` is the sidebar dot's predicate (injected to keep this module
 * free of the read-state store). A session qualifies only when its
 * `attention_at` (a person-started turn ended, or it asked for human input)
 * is unseen, so automatic orchestrator and worker turns stay out of the Inbox
 * and its badge, and only the session's owner is asked; one the viewer marked
 * unread still counts. When the server
 * lacks the `session_attention` capability, any unseen output qualifies.
 * Rows with pending approvals are skipped — they're already listed as
 * approval items, and one session shouldn't appear twice. Muted sessions are
 * skipped too, matching their hidden sidebar dot; their approvals still list.
 */
export function collectUnreadInboxItems(
  rows: Conversation[],
  isUnseen: (id: string, updatedAt: number, status: string | undefined) => boolean,
  isMarkedUnread: (id: string) => boolean = () => false,
  attentionSupported = false,
): UnreadInboxItem[] {
  // A row without a stamp (0, null, or built client-side) never needed the viewer.
  // Only the session's owner is asked: project members and people it was shared
  // with would otherwise get each other's finished turns as FYIs.
  const needsViewer = (row: Conversation) =>
    !attentionSupported ||
    isMarkedUnread(row.id) ||
    (!!row.attention_at &&
      isOwnerLevel(row.permission_level ?? null) &&
      isUnseen(row.id, row.attention_at, row.status));
  return rows
    .filter(
      (row) =>
        !row.archived &&
        (row.pending_elicitations_count ?? 0) === 0 &&
        showsUnreadFor(row, isUnseen(row.id, row.updated_at, row.status) && needsViewer(row)),
    )
    .sort((a, b) => b.updated_at - a.updated_at)
    .map((row) => ({ row, kind: row.status === "failed" ? "error" : "done" }));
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

// Ticket request reasons that are open asks for the viewer's decision or sign-off: a
// routed `needs-human` ask, or one awaiting product-ok or risk-ok. A cc is informational.
const TICKET_APPROVAL_REASONS: ReadonlySet<string> = new Set(["owner", "product-ok", "risk-ok"]);

/** Whether a ticket request needs the viewer's approval; unknown reasons don't count. */
export function isTicketApprovalRequest(item: { reason: string }): boolean {
  return TICKET_APPROVAL_REASONS.has(item.reason);
}

export const NEEDS_APPROVAL_GROUP = "Needs your approval" as const;
export const QUESTIONS_GROUP = "Questions for you" as const;
export const ANSWERED_GROUP = "Recently answered" as const;

/** Whether a ticket request is a plain question to the viewer rather than a sign-off. */
export function isTicketQuestion(item: { reason: string; ask_kind?: string }): boolean {
  return item.reason !== "cc" && item.ask_kind === "question";
}

/**
 * The Inbox's groups: questions for the viewer, then entries needing their approval,
 * each newest first, then everything else in its time groups.
 */
export function groupInboxEntriesByApproval<T extends { at: number }>(
  entries: T[],
  needsApproval: (entry: T) => boolean,
  now: Date = new Date(),
  isQuestion: (entry: T) => boolean = () => false,
  isAnswered: (entry: T) => boolean = () => false,
): {
  label:
    InboxTimeGroup | typeof NEEDS_APPROVAL_GROUP | typeof QUESTIONS_GROUP | typeof ANSWERED_GROUP;
  approval: boolean;
  entries: T[];
}[] {
  const newestFirst = (a: T, b: T) => b.at - a.at;
  const questions = entries.filter(isQuestion).sort(newestFirst);
  const approvals = entries
    .filter((entry) => !isQuestion(entry) && needsApproval(entry))
    .sort(newestFirst);
  const answered = entries.filter(isAnswered).sort(newestFirst);
  const rest = groupInboxEntries(
    entries.filter((entry) => !isQuestion(entry) && !needsApproval(entry) && !isAnswered(entry)),
    now,
  ).map((group) => ({ ...group, approval: false }));
  return [
    ...(questions.length ? [{ label: QUESTIONS_GROUP, approval: true, entries: questions }] : []),
    ...(approvals.length
      ? [{ label: NEEDS_APPROVAL_GROUP, approval: true, entries: approvals }]
      : []),
    ...rest,
    ...(answered.length ? [{ label: ANSWERED_GROUP, approval: false, entries: answered }] : []),
  ];
}
