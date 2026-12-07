import { describe, expect, it } from "vitest";

import type { NeedsYouItem } from "./ottoApi";
import {
  BURST_LIMIT,
  DEFAULT_OTTO_NOTIFICATION_PREFS,
  EMPTY_SEEN_RECORD,
  FROM_OTTO_BODY_MAX,
  NOTIFIED_TTL_MS,
  type OttoSeenRecord,
  type OttoSnapshot,
  applyNotificationPrefsPatch,
  isQuietTime,
  notificationChannels,
  notificationPrefsFromWire,
  notificationPrefsPatchToWire,
  planOttoNotifications,
  unreadKeyOf,
} from "./ottoNotifications";

function item(id: string, overrides: Partial<NeedsYouItem> = {}): NeedsYouItem {
  return {
    id,
    kind: "decision",
    title: `Choose ${id}`,
    where: "web-app · T-14",
    waitingSinceMs: 0,
    why: null,
    href: `/tickets/${id}`,
    refs: { ticketId: id, sessionId: null, elicitationId: null },
    ...overrides,
  };
}

const snapshot = (
  items: NeedsYouItem[] | null,
  unreadKey: string | null = null,
  unreadPreview: string | null = null,
) => ({ items, unreadKey, unreadPreview }) satisfies OttoSnapshot;

interface Step {
  snap: OttoSnapshot;
  quiet?: boolean;
  viewingOtto?: boolean;
  /** Minutes after the start. */
  at?: number;
}

/** Feeds snapshots in order, as one tab would, and returns each step's notification titles. */
function run(
  steps: Step[],
  start: OttoSeenRecord | null = null,
  startSnoozes: Record<string, number> = {},
) {
  let record = start;
  let snoozed = startSnoozes;
  const out = steps.map(({ snap, quiet = false, viewingOtto = false, at = 0 }) => {
    const planned = planOttoNotifications(record, snap, {
      quiet,
      viewingOtto,
      nowMs: at * 60_000,
      snoozed,
    });
    record = planned.record;
    snoozed = planned.snoozed;
    return planned.notifications.map((notification) => notification.title);
  });
  return { out, record, snoozed };
}

/** The record a first visit leaves, with `items` already there. */
const firstVisit = (items: NeedsYouItem[]): OttoSeenRecord =>
  planOttoNotifications(null, snapshot(items), { quiet: false, viewingOtto: false, nowMs: 0 })
    .record;

describe("Otto's notifications", () => {
  it("notifies nothing already there on a first visit", () => {
    expect(run([{ snap: snapshot([item("T-1")], "item:m1") }]).out).toEqual([[]]);
  });

  it("notifies each new item once, however often the list refreshes", () => {
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1")]) },
        { snap: snapshot([item("T-1")]) },
        { snap: snapshot([item("T-1"), item("T-2")]) },
      ]).out,
    ).toEqual([[], ["Otto · Choose T-1"], [], ["Otto · Choose T-2"]]);
  });

  it("notifies what arrived while the app was closed, and nothing twice, after a reload", () => {
    const before = run([{ snap: snapshot([item("T-1")]) }]).record;
    // A reload starts from the stored record, not from nothing.
    expect(run([{ snap: snapshot([item("T-1"), item("T-2")]) }], before).out).toEqual([
      ["Otto · Choose T-2"],
    ]);
  });

  it("doesn't notify again when a capped list drops an item and lists it later", () => {
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1")]) },
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1")]), at: 60 },
      ]).out,
    ).toEqual([[], ["Otto · Choose T-1"], [], []]);
  });

  it("forgets an item a week after it was last listed", () => {
    const { out } = run([
      { snap: snapshot([]) },
      { snap: snapshot([item("T-1")]) },
      { snap: snapshot([]), at: NOTIFIED_TTL_MS / 60_000 + 1 },
      { snap: snapshot([item("T-1")]), at: NOTIFIED_TTL_MS / 60_000 + 2 },
    ]);
    expect(out.at(-1)).toEqual(["Otto · Choose T-1"]);
  });

  it("notifies again when the ask changes", () => {
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1")]) },
        { snap: snapshot([item("T-1", { title: "Answer the follow-up" })]) },
      ]).out,
    ).toEqual([[], ["Otto · Choose T-1"], ["Otto · Answer the follow-up"]]);
  });

  it("notifies a snoozed item when it comes back, even in quiet hours", () => {
    const result = run(
      [
        { snap: snapshot([]), at: 10 },
        { snap: snapshot([item("T-1")]), quiet: true, at: 31 },
        { snap: snapshot([item("T-1")]), at: 32 },
      ],
      firstVisit([item("T-1")]),
      { "T-1": 30 * 60_000 },
    );
    expect(result.out).toEqual([[], ["Otto · Choose T-1"], []]);
    expect(result.snoozed).toEqual({});
  });

  it("holds new items in quiet hours and sends them when the hours end, but not reminders", () => {
    const reminder = item("R-1", { kind: "reminder", title: "Review the design" });
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1"), reminder]), quiet: true },
        { snap: snapshot([item("T-1"), reminder]), quiet: true },
        { snap: snapshot([item("T-1"), reminder]) },
      ]).out,
    ).toEqual([[], ["Otto · Review the design"], [], ["Otto · Choose T-1"]]);
  });

  it("sums up a burst instead of sending each one", () => {
    const many = Array.from({ length: BURST_LIMIT + 2 }, (_, index) => item(`T-${index}`));
    const { out } = run([{ snap: snapshot([]) }, { snap: snapshot(many) }]);
    expect(out[1]).toEqual([`Otto · ${many.length} things need you`]);
  });

  it("alerts for a session's approval under the session's own tag, so the browser shows one", () => {
    const approval = item("A-1", {
      kind: "approval",
      title: "Approve: run the build",
      refs: { ticketId: null, sessionId: "s1", elicitationId: "e1" },
    });
    const { notifications } = planOttoNotifications(firstVisit([]), snapshot([approval]), {
      quiet: false,
      viewingOtto: false,
      nowMs: 0,
    });
    expect(notifications).toEqual([
      expect.objectContaining({
        title: "Otto · Approve: run the build",
        tag: "omnigent:session:s1",
      }),
    ]);
  });

  it("doesn't tell an older message again when a window plans from an older fetch", () => {
    const { out } = run([
      { snap: snapshot([]) },
      { snap: snapshot([], "item:m1") },
      { snap: snapshot([], "item:m2") },
      // A second window, still holding the first fetch, plans with m1.
      { snap: snapshot([], "item:m1") },
    ]);
    expect(out).toEqual([[], ["Otto"], ["Otto"], []]);
  });

  it("tells the person about each new message from Otto, even while an earlier one is unread", () => {
    const { out } = run([
      { snap: snapshot([]) },
      { snap: snapshot([], "item:m1", "The Lead replied.") },
      { snap: snapshot([], "item:m1", "The Lead replied.") },
      { snap: snapshot([], "item:m2", "The build is done.") },
    ]);
    expect(out).toEqual([[], ["Otto"], [], ["Otto"]]);
  });

  it("shows only the first line of Otto's message, clipped, as the body", () => {
    const body = (preview: string | null) =>
      planOttoNotifications(EMPTY_SEEN_RECORD, snapshot([], "item:m1", preview), {
        quiet: false,
        viewingOtto: false,
        nowMs: 0,
      }).notifications[0]?.body;
    expect(body("\n  The Lead replied.  \nSecond line")).toBe("The Lead replied.");
    const long = body("x".repeat(FROM_OTTO_BODY_MAX + 10)) ?? "";
    expect([...long]).toHaveLength(FROM_OTTO_BODY_MAX);
    expect(long.endsWith("…")).toBe(true);
    expect(body(null)).toBe("Otto has something for you.");
  });

  it("holds Otto's message through quiet hours, and across a reload", () => {
    const quiet = run([{ snap: snapshot([]) }, { snap: snapshot([], "item:m1"), quiet: true }]);
    expect(quiet.out).toEqual([[], []]);
    expect(run([{ snap: snapshot([], "item:m1") }], quiet.record).out).toEqual([["Otto"]]);
  });

  it("still tells the person about Otto's messages when the Needs-you list can't load", () => {
    const seeded = run([{ snap: snapshot([item("T-1")]) }]).record;
    const { out, record } = run([{ snap: snapshot(null, "item:m1") }], seeded);
    expect(out).toEqual([["Otto"]]);
    // Nothing about the list is forgotten while it can't load; Otto's message joins it.
    expect(Object.keys(record?.notified ?? {})).toHaveLength(2);
  });

  it("stays silent while the person is looking at Otto, and doesn't catch up afterwards", () => {
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1")], "item:m1"), viewingOtto: true },
        { snap: snapshot([item("T-1")], "item:m1") },
      ]).out,
    ).toEqual([[], [], []]);
  });

  it("uses the item's title and place, and opens the item", () => {
    const seeded = run([{ snap: snapshot([]) }]).record;
    const { notifications } = planOttoNotifications(seeded, snapshot([item("T-1")]), {
      quiet: false,
      viewingOtto: false,
      nowMs: 0,
    });
    expect(notifications[0]).toMatchObject({
      kind: "needs_you",
      title: "Otto · Choose T-1",
      body: "web-app · T-14",
      href: "/tickets/T-1",
    });
  });

  it("names Otto's newest unread message by id, or by its text when there's no id", () => {
    expect(unreadKeyOf({ unread: false, unreadItemId: "m1", unreadPreview: "x" })).toBeNull();
    expect(unreadKeyOf({ unread: true, unreadItemId: "m1", unreadPreview: "x" })).toBe("item:m1");
    expect(unreadKeyOf({ unread: true, unreadItemId: null, unreadPreview: "x" })).toBe("preview:x");
  });
});

describe("quiet hours", () => {
  const hours = { enabled: true, startHour: 9, endHour: 18, timezone: "UTC" };
  // Wednesday 2026-12-02, in UTC.
  const at = (day: number, hour: number) => new Date(Date.UTC(2026, 11, day, hour, 30));

  it("are quiet outside weekday working hours and all weekend", () => {
    expect(isQuietTime(hours, at(2, 10))).toBe(false);
    expect(isQuietTime(hours, at(2, 8))).toBe(true);
    expect(isQuietTime(hours, at(2, 18))).toBe(true);
    expect(isQuietTime(hours, at(5, 12))).toBe(true);
    expect(isQuietTime(hours, at(6, 12))).toBe(true);
  });

  it("handle working hours that cross midnight, and turning them off", () => {
    const night = { enabled: true, startHour: 22, endHour: 6, timezone: "UTC" };
    expect(isQuietTime(night, at(2, 23))).toBe(false);
    expect(isQuietTime(night, at(2, 3))).toBe(false);
    expect(isQuietTime(night, at(2, 12))).toBe(true);
    // Monday 03:00 is the tail of Sunday's shift, which is the weekend; Saturday 03:00 is Friday's.
    expect(isQuietTime(night, at(7, 3))).toBe(true);
    expect(isQuietTime(night, at(5, 3))).toBe(false);
    expect(isQuietTime({ ...hours, enabled: false }, at(5, 3))).toBe(false);
  });

  it("never hold weekday alerts when start and end are the same hour", () => {
    const none = { ...hours, startHour: 9, endHour: 9 };
    expect(isQuietTime(none, at(2, 3))).toBe(false);
    expect(isQuietTime(none, at(5, 12))).toBe(true);
  });

  it("read the hours in the person's zone, not the device's", () => {
    const newYork = { ...hours, timezone: "America/New_York" };
    // 15:30 UTC is 10:30 in New York; 13:30 UTC is 08:30 there.
    expect(isQuietTime(newYork, at(2, 15))).toBe(false);
    expect(isQuietTime(newYork, at(2, 13))).toBe(true);
    // Saturday 01:30 UTC is still Friday evening in New York, which is outside working hours.
    expect(isQuietTime(newYork, at(5, 1))).toBe(true);
    // 15:30 UTC on Saturday is a weekend there too.
    expect(isQuietTime(newYork, at(5, 15))).toBe(true);
  });
});

describe("preferences", () => {
  it("send only the fields being changed", () => {
    expect(
      notificationPrefsPatchToWire({ sound: true, quietHours: { timezone: "Europe/London" } }),
    ).toEqual({
      sound: true,
      quiet_hours: { timezone: "Europe/London" },
    });
    expect(
      applyNotificationPrefsPatch(DEFAULT_OTTO_NOTIFICATION_PREFS, { quietHours: { startHour: 8 } })
        .quietHours,
    ).toEqual({ ...DEFAULT_OTTO_NOTIFICATION_PREFS.quietHours, startHour: 8 });
    expect(notificationPrefsPatchToWire({ suggestions: "more" })).toEqual({ suggestions: "more" });
    expect(
      applyNotificationPrefsPatch(DEFAULT_OTTO_NOTIFICATION_PREFS, { suggestions: "quiet" })
        .suggestions,
    ).toBe("quiet");
  });

  it("fall back to the defaults field by field", () => {
    expect(notificationPrefsFromWire(null)).toEqual(DEFAULT_OTTO_NOTIFICATION_PREFS);
    expect(
      notificationPrefsFromWire({
        toasts: false,
        desktop: "loud" as never,
        suggestions: "often" as never,
        quiet_hours: { enabled: false, start_hour: 25, end_hour: 17, timezone: "Mars/Olympus" },
      }),
    ).toEqual({
      toasts: false,
      sound: false,
      desktop: "needs_you",
      suggestions: "normal",
      quietHours: { enabled: false, startHour: 9, endHour: 17, timezone: null },
    });
    expect(
      notificationPrefsFromWire({
        quiet_hours: { enabled: true, start_hour: 8, end_hour: 16, timezone: "Europe/London" },
      }).quietHours.timezone,
    ).toBe("Europe/London");
    expect(notificationPrefsFromWire({ suggestions: "more" }).suggestions).toBe("more");
  });

  it("send desktop alerts for Needs you by default, and Otto's messages only when chosen", () => {
    const needsYou = {
      kind: "needs_you",
      key: "k",
      tag: "g",
      title: "t",
      body: "b",
      href: "/",
    } as const;
    const fromOtto = { ...needsYou, kind: "from_otto" } as const;
    const prefs = DEFAULT_OTTO_NOTIFICATION_PREFS;
    expect(notificationChannels(needsYou, prefs)).toEqual({
      toast: true,
      desktop: true,
      sound: false,
    });
    expect(notificationChannels(fromOtto, prefs)).toEqual({
      toast: true,
      desktop: false,
      sound: false,
    });
    expect(notificationChannels(fromOtto, { ...prefs, desktop: "all", sound: true })).toEqual({
      toast: true,
      desktop: true,
      sound: true,
    });
    expect(
      notificationChannels(needsYou, { ...prefs, toasts: false, desktop: "off", sound: true }),
    ).toEqual({ toast: false, desktop: false, sound: false });
  });
});
