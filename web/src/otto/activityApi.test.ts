import { describe, expect, it } from "vitest";

import {
  type ActivityEntry,
  activityPageFromWire,
  groupActivity,
  listOttoActivity,
} from "./activityApi";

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

describe("the preview stub", () => {
  it("filters by kind and pages back by seq", async () => {
    const messages = await listOttoActivity({ filter: "messages" });
    expect(new Set(messages.entries.map((item) => item.kind))).toEqual(
      new Set(["message_in", "message_out"]),
    );

    const first = await listOttoActivity({ limit: 2 });
    expect(first.entries.map((item) => item.seq)).toEqual([7, 6]);
    expect(first.nextBefore).toBe(6);
    const next = await listOttoActivity({ before: first.nextBefore, limit: 2 });
    expect(next.entries.map((item) => item.seq)).toEqual([5, 4]);
  });
});
