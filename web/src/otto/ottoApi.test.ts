import { beforeEach, describe, expect, it } from "vitest";

import {
  OTTO_STUB_SESSION_ID,
  getOttoStatus,
  listNeedsYou,
  listOttoItems,
  needsYouFromWire,
  needsYouListFromWire,
  ottoStatusFromWire,
  resetOttoStub,
  sendToOtto,
  snoozeNeedsYou,
  snoozeUntil,
} from "./ottoApi";
import { toOttoChatEntries } from "./ottoChat";

beforeEach(() => resetOttoStub());

describe("Otto wire shapes", () => {
  it("reads the status, treating an unknown state as ready", () => {
    expect(
      ottoStatusFromWire({
        session_id: "s1",
        state: "dreaming" as never,
        needs_you_count: -2,
        unread: true,
        unread_item_id: "m9",
        first_run: false,
      }),
    ).toEqual({
      sessionId: "s1",
      state: "ready",
      offlineReason: null,
      needsYouCount: 0,
      unread: true,
      unreadItemId: "m9",
      firstRun: false,
    });
  });

  it("keeps known Needs-you rows with in-app links only", () => {
    const items = needsYouFromWire([
      { id: "a", kind: "decision", title: "Choose", waiting_since: 100, href: "/tickets/T-1" },
      { id: "b", kind: "approval", title: "Approve", waiting_since: 100, href: "https://x.test" },
      { id: "c", kind: "gossip" as never, title: "Nope", waiting_since: 100 },
    ]);
    expect(items).toEqual([
      {
        id: "a",
        kind: "decision",
        title: "Choose",
        where: null,
        waitingSinceMs: 100_000,
        why: null,
        href: "/tickets/T-1",
        refs: { ticketId: null, sessionId: null, elicitationId: null },
      },
      {
        id: "b",
        kind: "approval",
        title: "Approve",
        where: null,
        waitingSinceMs: 100_000,
        why: null,
        href: null,
        refs: { ticketId: null, sessionId: null, elicitationId: null },
      },
    ]);
  });
});

describe("Needs-you list wire shape", () => {
  it("reads has_more and ignores the extra project and refs fields", () => {
    const list = needsYouListFromWire({
      items: [
        {
          id: "a",
          kind: "decision",
          title: "Choose",
          waiting_since: 1,
          project: { id: "p1", name: "web-app", board: "factory" },
          refs: { ticket_id: "t1" },
        },
      ],
      has_more: true,
    });
    expect(list.hasMore).toBe(true);
    expect(list.items[0]).not.toHaveProperty("project");
  });
});

describe("Needs-you refs", () => {
  it("keeps what an item is about", () => {
    const [item] = needsYouFromWire([
      {
        id: "a",
        kind: "approval",
        title: "Approve",
        waiting_since: 1,
        refs: { session_id: "s1", elicitation_id: "e1" },
      },
    ]);
    expect(item.refs).toEqual({ ticketId: null, sessionId: "s1", elicitationId: "e1" });
  });
});

describe("snooze times", () => {
  // Wednesday 2026-12-02 15:30 local time.
  const wednesday = new Date(2026, 11, 2, 15, 30);

  it("comes back in an hour, tomorrow at 9 or next Monday at 9", () => {
    expect(snoozeUntil("hour", wednesday)).toEqual(new Date(2026, 11, 2, 16, 30));
    expect(snoozeUntil("tomorrow", wednesday)).toEqual(new Date(2026, 11, 3, 9, 0));
    expect(snoozeUntil("next_week", wednesday)).toEqual(new Date(2026, 11, 7, 9, 0));
  });

  it("skips to the following Monday when it's already Monday", () => {
    const monday = new Date(2026, 11, 7, 8, 0);
    expect(snoozeUntil("next_week", monday)).toEqual(new Date(2026, 11, 14, 9, 0));
  });
});

describe("the preview stub", () => {
  it("shows a conversation whose background turn reaches the chat only through tell_person", async () => {
    const status = await getOttoStatus();
    expect(status).toMatchObject({ sessionId: OTTO_STUB_SESSION_ID, firstRun: false });
    const entries = toOttoChatEntries(await listOttoItems(OTTO_STUB_SESSION_ID));
    const texts = entries.flatMap((entry) => (entry.kind === "otto" ? [entry.text] : []));
    expect(texts).toEqual([
      "Done. I've asked the web-app Lead.",
      "The Lead replied: T-12's build is queued and starts as soon as you approve the design.",
    ]);
  });

  it("keeps a sent message with an honest preview reply", async () => {
    await sendToOtto("What needs me?");
    const entries = toOttoChatEntries(await listOttoItems(OTTO_STUB_SESSION_ID));
    expect(entries.slice(-2)).toMatchObject([
      { kind: "person", text: "What needs me?" },
      { kind: "otto", text: expect.stringContaining("not connected yet") },
    ]);
  });

  it("drops a snoozed item from Needs you and its count", async () => {
    const before = (await listNeedsYou()).items;
    await snoozeNeedsYou(before[0].id, new Date(), "hour");
    expect((await listNeedsYou()).items.map((item) => item.id)).not.toContain(before[0].id);
    expect((await getOttoStatus()).needsYouCount).toBe(before.length - 1);
  });
});
