import { beforeEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { fetchSideChats, groupSideChatsByResponse, sideChatsQueryKey } from "./sideChatAnchors";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

describe("groupSideChatsByResponse", () => {
  const time = (epochS: number) =>
    new Date(epochS * 1000).toLocaleTimeString([], {
      hour: "numeric",
      minute: "2-digit",
      second: "2-digit",
    });

  it("groups side chats under the response each was forked from, oldest first", () => {
    const grouped = groupSideChatsByResponse([
      { id: "side_3", title: "Side chat", created_at: 300, source_response_id: "resp_a" },
      { id: "side_2", title: "Side chat", created_at: 200, source_response_id: "resp_b" },
      { id: "side_1", title: "Side chat", created_at: 100, source_response_id: "resp_a" },
    ]);

    expect(grouped.get("resp_a")).toEqual([
      { id: "side_1", label: `Side chat, ${time(100)}` },
      { id: "side_3", label: `Side chat, ${time(300)}` },
    ]);
    expect(grouped.get("resp_b")).toEqual([{ id: "side_2", label: `Side chat, ${time(200)}` }]);
  });

  it("gives side chats without an anchor no link", () => {
    const grouped = groupSideChatsByResponse([
      { id: "old_side_chat" },
      { id: "empty", source_response_id: "" },
      { id: "null", source_response_id: null },
    ]);

    expect(grouped.size).toBe(0);
  });

  it("names a side chat by its own title once it has one", () => {
    const grouped = groupSideChatsByResponse([
      { id: "side_1", title: "  Check the migration  ", source_response_id: "resp_a" },
      { id: "side_2", title: null, source_response_id: "resp_a" },
    ]);

    expect(grouped.get("resp_a")?.map((link) => link.label)).toEqual([
      "Check the migration",
      "Side chat",
    ]);
  });
});

describe("fetchSideChats", () => {
  beforeEach(() => vi.mocked(authenticatedFetch).mockReset());

  it("reads the parent's side-chat list", async () => {
    const rows = [{ id: "side_1", source_response_id: "resp_a" }];
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ data: rows }), { status: 200 }),
    );

    await expect(fetchSideChats("conv/1")).resolves.toEqual(rows);
    expect(vi.mocked(authenticatedFetch).mock.calls[0][0]).toBe(
      "/v1/sessions/conv%2F1/side_chats?limit=20",
    );
  });

  it("lists none for a server without the route", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response("", { status: 404 }));

    await expect(fetchSideChats("conv_1")).resolves.toEqual([]);
  });

  it("rejects a failed read", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response("", { status: 500 }));

    await expect(fetchSideChats("conv_1")).rejects.toThrow("Could not load side chats");
  });

  it("keys the cache per parent, as the Workspace rail does", () => {
    expect(sideChatsQueryKey("conv_1")).toEqual(["conversation", "conv_1", "side_chats"]);
  });
});
