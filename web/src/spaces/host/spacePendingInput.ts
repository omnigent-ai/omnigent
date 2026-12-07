// What a space learns about the viewer's sessions waiting for their answer: which session, what
// kind of prompt, how many and since when. Never the prompt itself, its options or the answer.

import type { Conversation } from "@/hooks/useConversations";
import type { InboxItem } from "@/lib/inbox";
import type { ElicitationRequest } from "@/lib/events";

import type { SpacePendingInputItem, SpacePendingInputKind } from "../sdk/spaceProtocol";

/** A question the agent asked, a permission it waits for, or anything else (a sign-in page). */
export function pendingInputKind(elicitation: ElicitationRequest): SpacePendingInputKind {
  if (elicitation.askUserQuestion) return "question";
  if (elicitation.mode === "url") return "other";
  return "permission";
}

/**
 * Each waiting row's prompts, keeping a row's last loaded prompts while its replacement snapshot
 * loads or fails, so the children it mirrors stay listed. A row that stops waiting, is archived
 * or leaves `rows` is dropped; a loaded snapshot replaces what was kept.
 */
export function retainedItemsBySession(
  rows: readonly Conversation[],
  loaded: Readonly<Record<string, readonly InboxItem[]>>,
  previous: Readonly<Record<string, readonly InboxItem[]>>,
): Record<string, readonly InboxItem[]> {
  const retained: Record<string, readonly InboxItem[]> = {};
  for (const row of rows) {
    if (row.archived || (row.pending_elicitations_count ?? 0) <= 0) continue;
    const items = Object.hasOwn(loaded, row.id) ? loaded[row.id] : previous[row.id];
    if (items) retained[row.id] = items;
  }
  return retained;
}

/** Where a session's waiting prompts are shown: its own row, or the parent row mirroring them. */
export interface PendingInputTarget {
  /** The sidebar row whose snapshot carries the prompts. */
  rowId: string;
  /** The session's own prompts there. */
  items: readonly InboxItem[];
}

/**
 * Each waiting session's prompts by session ID. A child (sub-agent) session is not a sidebar
 * row: its prompts are mirrored into its parent's, so it is found there by the session that
 * owns each prompt. A session with its own row keeps that row.
 */
export function pendingInputTargets(
  rows: readonly Conversation[],
  itemsBySession: Readonly<Record<string, readonly InboxItem[]>>,
): Map<string, PendingInputTarget> {
  const targets = new Map<string, PendingInputTarget>();
  const rowIds = new Set(rows.map((row) => row.id));
  for (const row of rows) {
    if (row.archived || (row.pending_elicitations_count ?? 0) <= 0) continue;
    const items = itemsBySession[row.id] ?? [];
    targets.set(row.id, { rowId: row.id, items });
    for (const item of items) {
      const child = item.resolveSessionId;
      if (child === row.id || rowIds.has(child)) continue;
      const target = targets.get(child);
      if (target && target.rowId !== row.id) continue;
      targets.set(child, { rowId: row.id, items: [...(target?.items ?? []), item] });
    }
  }
  return targets;
}

/**
 * The sessions of `rows` that wait for the viewer, newest first, and the child sessions whose
 * prompts those rows mirror. `rows` carry the counts with answers in flight already subtracted,
 * so an answer given anywhere drops its session at once; `itemsBySession` are each row's prompts
 * from its own snapshot, which name each session's kind once they've loaded.
 */
/** A waiting session, and the sidebar row whose snapshot carries its prompts (its own, or its parent's). */
export interface PendingInputEntry {
  item: SpacePendingInputItem;
  rowId: string;
}

/**
 * The waiting list the space is told, keeping a session that was waiting while the row carrying its
 * prompts is not in the loaded window: the window can leave out a session that is still waiting, so
 * its absence is not an answer. A session whose row is loaded is dropped once that row has no prompts
 * left for it (answers in flight already subtract them); anything still waiting is in `current`.
 */
export function keepUnloadedPendingInput(
  previous: readonly PendingInputEntry[],
  current: readonly PendingInputEntry[],
  serverRows: readonly Conversation[],
): PendingInputEntry[] {
  const listed = new Set(current.map((entry) => entry.item.sessionId));
  const loaded = new Set(serverRows.map((row) => row.id));
  const kept = previous.filter(
    (entry) => !listed.has(entry.item.sessionId) && !loaded.has(entry.rowId),
  );
  return [...current, ...kept];
}

export function spacePendingInputItems(
  rows: readonly Conversation[],
  itemsBySession: Readonly<Record<string, readonly InboxItem[]>>,
): SpacePendingInputItem[] {
  const since = new Map(rows.map((row) => [row.id, row.updated_at]));
  const counts = new Map(rows.map((row) => [row.id, row.pending_elicitations_count ?? 0]));
  return [...pendingInputTargets(rows, itemsBySession)]
    .map(([sessionId, target]) => ({
      sessionId,
      kind: target.items[0] ? pendingInputKind(target.items[0].elicitation) : "other",
      count: sessionId === target.rowId ? (counts.get(sessionId) ?? 0) : target.items.length,
      since: since.get(target.rowId) ?? 0,
    }))
    .sort((a, b) => b.since - a.since);
}
