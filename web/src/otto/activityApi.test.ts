import { describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { ApiError } from "@/lib/sessionsApi";

import {
  type ActivityEntry,
  activityPageFromWire,
  groupActivity,
  listOttoActivity,
} from "./activityApi";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

function entry(overrides: Partial<ActivityEntry>): ActivityEntry {
  return {
    seq: 1,
    id: "e1",
    atMs: 1_000,
    kind: "action",
    threadId: null,
    counterpart: null,
    counterpartHref: null,
    text: "Did a thing",
    truncated: false,
    told: null,
    href: null,
    ...overrides,
  };
}

describe("Activity wire shape", () => {
  it("keeps known kinds and in-app links only", () => {
    const page = activityPageFromWire({
      entries: [
        {
          seq: 2,
          id: "a",
          at: 10,
          kind: "message_in",
          thread_id: "t1",
          counterpart: { label: "web-app Lead", href: "https://example.com/" },
          text: "Hi",
          truncated: true,
          told: { status: "not_told", reason: "Not news." },
          href: "/tickets/T-12",
        },
        { seq: 1, id: "b", at: 5, kind: "gossip" as never, text: "?" },
        {
          seq: 0,
          id: "c",
          at: 1,
          kind: "action",
          counterpart: { label: "x", href: "//example.com/" },
          text: "Elsewhere",
          href: "/\\example.com/",
        },
      ],
      next_before: 1,
    });
    expect(page).toEqual({
      entries: [
        {
          seq: 2,
          id: "a",
          atMs: 10_000,
          kind: "message_in",
          threadId: "t1",
          counterpart: "web-app Lead",
          counterpartHref: null,
          text: "Hi",
          truncated: true,
          told: { status: "not_told", reason: "Not news." },
          href: "/tickets/T-12",
        },
        expect.objectContaining({ id: "c", counterpartHref: null, href: null }),
      ],
      nextBefore: 1,
    });
  });
});

describe("grouping by thread", () => {
  it("puts a thread's entries together, oldest first, and orders threads by latest entry", () => {
    const groups = groupActivity([
      entry({ seq: 5, id: "e5", atMs: 500, threadId: "lead", counterpart: "Lead" }),
      entry({ seq: 4, id: "e4", atMs: 400 }),
      entry({ seq: 3, id: "e3", atMs: 300, threadId: "lead", counterpart: "Lead" }),
      entry({ seq: 2, id: "e2", atMs: 200, threadId: "pe", counterpart: "Platform Engineer" }),
    ]);
    expect(groups.map((group) => group.entries.map((item) => item.id))).toEqual([
      ["e3", "e5"],
      ["e4"],
      ["e2"],
    ]);
    expect(groups[0]).toMatchObject({ counterpart: "Lead", lastAtMs: 500 });
  });
});

describe("reading Activity", () => {
  const page = {
    object: "assistant.activity",
    entries: [
      { seq: 7, id: "7", at: 70, kind: "notice", thread_id: "t1", text: "Couldn't deliver." },
    ],
    next_before: 7,
  };

  it("asks the server for one filtered page, older than the cursor", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response(JSON.stringify(page)));
    const result = await listOttoActivity({ before: 12, filter: "actions", limit: 20 });
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/assistant/activity?limit=20&before=12&kind=action%2Creminder",
    );
    expect(result.nextBefore).toBe(7);
    expect(result.entries[0]).toMatchObject({ seq: 7, kind: "notice", threadId: "t1" });
  });

  it("asks for every kind when the filter is All", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response(JSON.stringify(page)));
    await listOttoActivity();
    expect(authenticatedFetch).toHaveBeenCalledWith("/v1/assistant/activity?limit=50");
  });

  it("fails with the server's error", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ detail: "Activity is for the person" }), { status: 403 }),
    );
    await expect(listOttoActivity()).rejects.toBeInstanceOf(ApiError);
  });
});
