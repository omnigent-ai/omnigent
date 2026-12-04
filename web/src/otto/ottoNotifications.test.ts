import { describe, expect, it } from "vitest";

import type { NeedsYouItem } from "./ottoApi";
import {
  DEFAULT_OTTO_NOTIFICATION_PREFS,
  INITIAL_NOTIFIER_STATE,
  type OttoNotifierState,
  type OttoSnapshot,
  isQuietTime,
  notificationChannels,
  notificationPrefsFromWire,
  planOttoNotifications,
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
    ...overrides,
  };
}

const snapshot = (items: NeedsYouItem[], unread = false, unreadPreview: string | null = null) =>
  ({ items, unread, unreadPreview }) satisfies OttoSnapshot;

const AWAKE = { quiet: false, viewingOtto: false };
const QUIET = { quiet: true, viewingOtto: false };

/** Feeds snapshots in order and returns every notification's key, per step. */
function run(
  steps: { snap: OttoSnapshot; context?: { quiet: boolean; viewingOtto: boolean } }[],
): string[][] {
  let state: OttoNotifierState = INITIAL_NOTIFIER_STATE;
  return steps.map(({ snap, context = AWAKE }) => {
    const planned = planOttoNotifications(state, snap, context);
    state = planned.state;
    return planned.notifications.map((notification) => notification.key);
  });
}

describe("Otto's notifications", () => {
  it("notifies nothing already there when the app loads", () => {
    expect(run([{ snap: snapshot([item("T-1")], true) }])).toEqual([[]]);
  });

  it("notifies each new item once, however often the list refreshes", () => {
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1")]) },
        { snap: snapshot([item("T-1")]) },
        { snap: snapshot([item("T-1"), item("T-2")]) },
      ]),
    ).toEqual([[], ["needs-you:T-1"], [], ["needs-you:T-2"]]);
  });

  it("notifies again when an item comes back from a snooze or asks something new", () => {
    expect(
      run([
        { snap: snapshot([item("T-1")]) },
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1")]) },
        { snap: snapshot([item("T-1", { title: "Answer the follow-up" })]) },
      ]),
    ).toEqual([[], [], ["needs-you:T-1"], ["needs-you:T-1"]]);
  });

  it("holds new items in quiet hours and sends them when the hours end, but not reminders", () => {
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1"), item("R-1", { kind: "reminder" })]), context: QUIET },
        { snap: snapshot([item("T-1"), item("R-1", { kind: "reminder" })]), context: QUIET },
        { snap: snapshot([item("T-1"), item("R-1", { kind: "reminder" })]) },
      ]),
    ).toEqual([[], ["needs-you:R-1"], [], ["needs-you:T-1"]]);
  });

  it("tells the person when Otto has something new for them, once", () => {
    let state = planOttoNotifications(INITIAL_NOTIFIER_STATE, snapshot([]), AWAKE).state;
    const arrived = planOttoNotifications(state, snapshot([], true, "The Lead replied."), AWAKE);
    expect(arrived.notifications).toEqual([
      {
        kind: "from_otto",
        key: "from-otto",
        title: "Otto",
        body: "The Lead replied.",
        href: "/otto",
      },
    ]);
    state = arrived.state;
    expect(planOttoNotifications(state, snapshot([], true), AWAKE).notifications).toEqual([]);
  });

  it("holds Otto's message through quiet hours and drops it once read", () => {
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([], true), context: QUIET },
        { snap: snapshot([], true), context: QUIET },
        { snap: snapshot([], true) },
      ]),
    ).toEqual([[], [], [], ["from-otto"]]);
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([], true), context: QUIET },
        { snap: snapshot([], false), context: QUIET },
        { snap: snapshot([], false) },
      ]),
    ).toEqual([[], [], [], []]);
  });

  it("stays silent while the person is looking at Otto, and doesn't catch up afterwards", () => {
    const viewing = { quiet: false, viewingOtto: true };
    expect(
      run([
        { snap: snapshot([]) },
        { snap: snapshot([item("T-1")], true), context: viewing },
        { snap: snapshot([item("T-1")], true) },
      ]),
    ).toEqual([[], [], []]);
  });

  it("uses the item's title and place, and opens the item", () => {
    const state = planOttoNotifications(INITIAL_NOTIFIER_STATE, snapshot([]), AWAKE).state;
    const { notifications } = planOttoNotifications(state, snapshot([item("T-1")]), AWAKE);
    expect(notifications[0]).toEqual({
      kind: "needs_you",
      key: "needs-you:T-1",
      title: "Otto · Choose T-1",
      body: "web-app · T-14",
      href: "/tickets/T-1",
    });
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
    expect(isQuietTime({ ...hours, enabled: false }, at(5, 3))).toBe(false);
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
  it("fall back to the defaults field by field", () => {
    expect(notificationPrefsFromWire(null)).toEqual(DEFAULT_OTTO_NOTIFICATION_PREFS);
    expect(
      notificationPrefsFromWire({
        toasts: false,
        desktop: "loud" as never,
        quiet_hours: { enabled: false, start_hour: 25, end_hour: 17, timezone: "Mars/Olympus" },
      }),
    ).toEqual({
      toasts: false,
      sound: false,
      desktop: "needs_you",
      quietHours: { enabled: false, startHour: 9, endHour: 17, timezone: "UTC" },
    });
    expect(
      notificationPrefsFromWire({
        quiet_hours: { enabled: true, start_hour: 8, end_hour: 16, timezone: "Europe/London" },
      }).quietHours.timezone,
    ).toBe("Europe/London");
  });

  it("send desktop alerts for Needs you by default, and Otto's messages only when chosen", () => {
    const needsYou = { kind: "needs_you", key: "k", title: "t", body: "b", href: "/" } as const;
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
