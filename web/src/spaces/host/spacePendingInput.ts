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
 * The sessions of `rows` that wait for the viewer, newest first. `rows` carry the counts with
 * answers in flight already subtracted, so an answer given anywhere drops its session at once;
 * `items` are the prompts the snapshots hold, which name each session's kind once they've loaded.
 */
export function spacePendingInputItems(
  rows: readonly Conversation[],
  items: readonly InboxItem[],
): SpacePendingInputItem[] {
  const kindBySession = new Map<string, SpacePendingInputKind>();
  for (const item of items) {
    if (!kindBySession.has(item.row.id)) {
      kindBySession.set(item.row.id, pendingInputKind(item.elicitation));
    }
  }
  return rows
    .filter((row) => !row.archived && (row.pending_elicitations_count ?? 0) > 0)
    .sort((a, b) => b.updated_at - a.updated_at)
    .map((row) => ({
      sessionId: row.id,
      kind: kindBySession.get(row.id) ?? "other",
      count: row.pending_elicitations_count ?? 0,
      since: row.updated_at,
    }));
}
