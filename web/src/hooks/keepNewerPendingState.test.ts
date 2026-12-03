import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";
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

describe("keepNewerPendingState", () => {
  it("keeps a newer cached pending state over a list read that started before it", () => {
    const client = new QueryClient();
    // A stream frame has already overlaid the re-asked prompt (count 1, revision 12).
    client.setQueryData(["conversations", "", false], {
      pages: [page([row("sess_1", 1, 12)])],
      pageParams: [undefined],
    });

    // The list read that started before the re-ask returns the answered state.
    const result = keepNewerPendingState(client, page([row("sess_1", 0, 10)]));

    expect(result.data[0]?.pending_elicitations_count).toBe(1);
    expect(result.data[0]?.pending_elicitations_revision).toBe(12);
  });

  it("takes a fetched pending state that is newer than the cache", () => {
    const client = new QueryClient();
    client.setQueryData(["conversations", "", false], {
      pages: [page([row("sess_1", 1, 10)])],
      pageParams: [undefined],
    });

    const fetched = page([row("sess_1", 0, 12)]);
    expect(keepNewerPendingState(client, fetched)).toBe(fetched);
  });

  it("leaves rows alone when the server sends no revision", () => {
    const client = new QueryClient();
    client.setQueryData(["conversations", "", false], {
      pages: [page([row("sess_1", 1, 12)])],
      pageParams: [undefined],
    });

    const fetched = page([row("sess_1", 0)]);
    expect(keepNewerPendingState(client, fetched)).toBe(fetched);
  });
});
