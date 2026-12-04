// When Otto gets the person's attention, and how. "Needs you" notifies when something new
// needs their action; "From Otto" when Otto has told them something they haven't read.
// Each item notifies once, nothing already on screen at load notifies, and quiet hours
// hold everything except reminders until they end.
import type { NeedsYouItem } from "./ottoApi";

export type DesktopAlerts = "needs_you" | "all" | "off";

export interface QuietHours {
  enabled: boolean;
  /** Working hours on weekdays, as whole hours 0–23; outside them, and on weekends, is quiet. */
  startHour: number;
  endHour: number;
  /** IANA zone the hours are read in, such as "Europe/London". */
  timezone: string;
}

/** The server reads the hours in UTC until the person's zone is sent. */
export const DEFAULT_TIMEZONE = "UTC";

/** This device's zone, or UTC where the browser doesn't say. */
export function deviceTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || DEFAULT_TIMEZONE;
  } catch {
    return DEFAULT_TIMEZONE;
  }
}

function isTimeZone(value: unknown): value is string {
  if (typeof value !== "string" || value === "") return false;
  try {
    return new Intl.DateTimeFormat("en-US", { timeZone: value }).resolvedOptions().timeZone !== "";
  } catch {
    return false;
  }
}

export interface OttoNotificationPrefs {
  toasts: boolean;
  sound: boolean;
  desktop: DesktopAlerts;
  quietHours: QuietHours;
}

export const DEFAULT_OTTO_NOTIFICATION_PREFS: OttoNotificationPrefs = {
  toasts: true,
  sound: false,
  desktop: "needs_you",
  quietHours: { enabled: true, startHour: 9, endHour: 18, timezone: DEFAULT_TIMEZONE },
};

/** `GET /v1/assistant/notifications`; `PATCH` takes any subset (proposed). */
export interface OttoNotificationPrefsWire {
  toasts: boolean;
  sound: boolean;
  desktop: DesktopAlerts;
  quiet_hours: { enabled: boolean; start_hour: number; end_hour: number; timezone: string };
}

const DESKTOP_CHOICES: readonly DesktopAlerts[] = ["needs_you", "all", "off"];

function hourOr(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 && value <= 23
    ? value
    : fallback;
}

/** Unknown or malformed fields fall back to the defaults, field by field. */
export function notificationPrefsFromWire(
  wire: Partial<OttoNotificationPrefsWire> | null,
): OttoNotificationPrefs {
  const fallback = DEFAULT_OTTO_NOTIFICATION_PREFS;
  const quiet = wire?.quiet_hours;
  return {
    toasts: typeof wire?.toasts === "boolean" ? wire.toasts : fallback.toasts,
    sound: typeof wire?.sound === "boolean" ? wire.sound : fallback.sound,
    desktop:
      wire?.desktop && DESKTOP_CHOICES.includes(wire.desktop) ? wire.desktop : fallback.desktop,
    quietHours: {
      enabled: typeof quiet?.enabled === "boolean" ? quiet.enabled : fallback.quietHours.enabled,
      startHour: hourOr(quiet?.start_hour, fallback.quietHours.startHour),
      endHour: hourOr(quiet?.end_hour, fallback.quietHours.endHour),
      timezone: isTimeZone(quiet?.timezone) ? quiet.timezone : fallback.quietHours.timezone,
    },
  };
}

export function notificationPrefsToWire(prefs: OttoNotificationPrefs): OttoNotificationPrefsWire {
  return {
    toasts: prefs.toasts,
    sound: prefs.sound,
    desktop: prefs.desktop,
    quiet_hours: {
      enabled: prefs.quietHours.enabled,
      start_hour: prefs.quietHours.startHour,
      end_hour: prefs.quietHours.endHour,
      timezone: prefs.quietHours.timezone,
    },
  };
}

const WEEKDAY_INDEX: Record<string, number> = {
  Sun: 0,
  Mon: 1,
  Tue: 2,
  Wed: 3,
  Thu: 4,
  Fri: 5,
  Sat: 6,
};

/** The weekday (0 is Sunday) and hour at `now` in `timezone`. */
function dayAndHourIn(timezone: string, now: Date): { day: number; hour: number } {
  try {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone: timezone,
      weekday: "short",
      hour: "numeric",
      hourCycle: "h23",
    }).formatToParts(now);
    const weekday = parts.find((part) => part.type === "weekday")?.value ?? "";
    const hour = Number(parts.find((part) => part.type === "hour")?.value);
    if (weekday in WEEKDAY_INDEX && Number.isInteger(hour)) {
      return { day: WEEKDAY_INDEX[weekday], hour: hour % 24 };
    }
  } catch {
    // An unknown zone reads as UTC below.
  }
  return { day: now.getUTCDay(), hour: now.getUTCHours() };
}

/** Quiet outside weekday working hours, and all weekend, in the person's zone. */
export function isQuietTime(quietHours: QuietHours, now: Date): boolean {
  if (!quietHours.enabled) return false;
  const { day, hour } = dayAndHourIn(quietHours.timezone, now);
  if (day === 0 || day === 6) return true;
  const { startHour, endHour } = quietHours;
  if (startHour === endHour) return false;
  const working =
    startHour < endHour ? hour >= startHour && hour < endHour : hour >= startHour || hour < endHour;
  return !working;
}

export type OttoNotification =
  | { kind: "needs_you"; key: string; title: string; body: string; href: string }
  | { kind: "from_otto"; key: string; title: string; body: string; href: string };

export interface OttoNotifierState {
  seeded: boolean;
  /** Needs-you items already notified (or already on screen), by `itemKey`. */
  notified: ReadonlySet<string>;
  wasUnread: boolean;
  /** Otto's unread message arrived in quiet hours and hasn't notified yet. */
  heldFromOtto: boolean;
}

export const INITIAL_NOTIFIER_STATE: OttoNotifierState = {
  seeded: false,
  notified: new Set(),
  wasUnread: false,
  heldFromOtto: false,
};

export interface OttoSnapshot {
  items: readonly NeedsYouItem[];
  unread: boolean;
  /** First line of Otto's newest unread message, when the server sends one. */
  unreadPreview: string | null;
}

/** A changed title means a changed ask, so it notifies again. */
function itemKey(item: NeedsYouItem): string {
  return `${item.id}\u0000${item.title}`;
}

export const OTTO_PAGE_PATH = "/otto";
const FROM_OTTO_FALLBACK = "Otto has something for you.";

/**
 * What to notify for one new snapshot, and the state to keep for the next.
 *
 * `viewingOtto` is true while the window is focused on Otto's page, where the person already
 * sees everything: new items count as notified and nothing fires.
 */
export function planOttoNotifications(
  state: OttoNotifierState,
  snapshot: OttoSnapshot,
  { quiet, viewingOtto }: { quiet: boolean; viewingOtto: boolean },
): { state: OttoNotifierState; notifications: OttoNotification[] } {
  const keys = new Map(snapshot.items.map((item) => [itemKey(item), item]));
  if (!state.seeded) {
    return {
      state: {
        seeded: true,
        notified: new Set(keys.keys()),
        wasUnread: snapshot.unread,
        heldFromOtto: false,
      },
      notifications: [],
    };
  }

  const notifications: OttoNotification[] = [];
  // Forget items that left the list, so one coming back from a snooze notifies again.
  const notified = new Set([...state.notified].filter((key) => keys.has(key)));
  for (const [key, item] of keys) {
    if (notified.has(key)) continue;
    if (viewingOtto) {
      notified.add(key);
      continue;
    }
    // A reminder is for the time the person chose, quiet or not.
    if (quiet && item.kind !== "reminder") continue;
    notified.add(key);
    notifications.push({
      kind: "needs_you",
      key: `needs-you:${item.id}`,
      title: `Otto · ${item.title}`,
      body: item.where ?? "Needs you",
      href: item.href ?? OTTO_PAGE_PATH,
    });
  }

  let heldFromOtto = snapshot.unread && state.heldFromOtto;
  const arrived = snapshot.unread && !state.wasUnread;
  if ((arrived || heldFromOtto) && !viewingOtto) {
    if (quiet) {
      heldFromOtto = true;
    } else {
      heldFromOtto = false;
      notifications.push({
        kind: "from_otto",
        key: "from-otto",
        title: "Otto",
        body: snapshot.unreadPreview ?? FROM_OTTO_FALLBACK,
        href: OTTO_PAGE_PATH,
      });
    }
  } else if (viewingOtto) {
    heldFromOtto = false;
  }

  return {
    state: { seeded: true, notified, wasUnread: snapshot.unread, heldFromOtto },
    notifications,
  };
}

/** Which channels a notification uses under the person's preferences. */
export function notificationChannels(
  notification: OttoNotification,
  prefs: OttoNotificationPrefs,
): { toast: boolean; desktop: boolean; sound: boolean } {
  const desktop =
    prefs.desktop === "all" || (prefs.desktop === "needs_you" && notification.kind === "needs_you");
  return { toast: prefs.toasts, desktop, sound: prefs.sound && (prefs.toasts || desktop) };
}
