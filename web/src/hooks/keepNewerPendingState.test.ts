import { describe, expect, it } from "vitest";
import { currentPendingOrder, noteStreamPendingState } from "@/lib/pendingStateLedger";
import {
  type Conversation,
  type ConversationsPage,
  keepNewerPendingState,
} from "./useConversations";

function row(id: string, count: number, revision?: number): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 1,
    updated_at: 1,
    labels: {},
    permission_level: 4,
    pending_elicitations_count: count,
    ...(revision === undefined ? {} : { pending_elicitations_revision: revision }),
  } as Conversation;
}

function page(rows: Conversation[]): ConversationsPage {
  return {
    object: "list",
    data: rows,
    first_id: rows[0]?.id ?? null,
    last_id: null,
    has_more: false,
  } as ConversationsPage;
}

function streamed(id: string, count: number, revision: number) {
  noteStreamPendingState([
    { id, pending_elicitations_count: count, pending_elicitations_revision: revision },
  ]);
}

describe("keepNewerPendingState", () => {
  it("keeps a stream report that arrived after the read started and is newer", () => {
    // Read starts; then a stream frame reports the re-asked prompt; then the read returns
    // the state from before the re-ask.
    const since = 0;
    streamed("sess_newer", 1, 12);

    const result = keepNewerPendingState(page([row("sess_newer", 0, 10)]), since);

    expect(result.data[0]?.pending_elicitations_count).toBe(1);
    expect(result.data[0]?.pending_elicitations_revision).toBe(12);
  });

  it("does not keep a report from before the read started, even with a larger revision", () => {
    // A server restart resets its revisions. The cached report predates this read, so the
    // read's authoritative (lower) revision wins instead of the stale count sticking.
    streamed("sess_reset", 1, 100);
    const since = currentPendingOrder();

    const fetched = page([row("sess_reset", 0, 0)]);
    expect(keepNewerPendingState(fetched, since)).toBe(fetched);
  });

  it("keeps a fetched row whose revision is newer than the stream report", () => {
    const since = 0;
    streamed("sess_fetched", 1, 10);

    const fetched = page([row("sess_fetched", 0, 12)]);
    expect(keepNewerPendingState(fetched, since)).toBe(fetched);
  });

  it("leaves rows alone when the server sends no revision", () => {
    const since = 0;
    streamed("sess_legacy", 1, 12);

    const fetched = page([row("sess_legacy", 0)]);
    expect(keepNewerPendingState(fetched, since)).toBe(fetched);
  });
});
