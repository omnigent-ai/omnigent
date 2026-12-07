// When Otto gets the person's attention, and how. "Needs you" notifies when something new
// needs their action; "From Otto" when Otto has told them something they haven't read.
// Each item notifies once, nothing already on screen at load notifies, and quiet hours
// hold everything except reminders until they end.
import type { NeedsYouItem } from "./ottoApi";

export type DesktopAlerts = "needs_you" | "all" | "off";

/** How many suggestions Otto attaches to its messages: quiet is 1 a day, normal 3, more 8. */
export type SuggestionFrequency = "quiet" | "normal" | "more";

export interface QuietHours {
  enabled: boolean;
  /** Working hours on weekdays, as whole hours 0–23; outside them, and on weekends, is quiet. */
  startHour: number;
  endHour: number;
  /** IANA zone the hours are read in, such as "Europe/London"; null until one is set. */
  timezone: string | null;
}

/** The zone the hours are read in while none is set. */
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
  suggestions: SuggestionFrequency;
}

export const DEFAULT_OTTO_NOTIFICATION_PREFS: OttoNotificationPrefs = {
  toasts: true,
  sound: false,
  desktop: "needs_you",
  quietHours: { enabled: true, startHour: 9, endHour: 18, timezone: null },
  suggestions: "normal",
};

/** `GET /v1/assistant/notifications`; `PATCH` takes any subset (proposed). */
export interface OttoNotificationPrefsWire {
  toasts: boolean;
  sound: boolean;
  desktop: DesktopAlerts;
  quiet_hours: {
    enabled: boolean;
    start_hour: number;
    end_hour: number;
    timezone: string | null;
  };
  suggestions: SuggestionFrequency;
}

const DESKTOP_CHOICES: readonly DesktopAlerts[] = ["needs_you", "all", "off"];
const SUGGESTION_CHOICES: readonly SuggestionFrequency[] = ["quiet", "normal", "more"];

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
    suggestions:
      wire?.suggestions && SUGGESTION_CHOICES.includes(wire.suggestions)
        ? wire.suggestions
        : fallback.suggestions,
    quietHours: {
      enabled: typeof quiet?.enabled === "boolean" ? quiet.enabled : fallback.quietHours.enabled,
      startHour: hourOr(quiet?.start_hour, fallback.quietHours.startHour),
      endHour: hourOr(quiet?.end_hour, fallback.quietHours.endHour),
      timezone: isTimeZone(quiet?.timezone) ? quiet.timezone : fallback.quietHours.timezone,
    },
  };
}

/** A change to some preferences; the server applies only what's sent. */
export interface OttoNotificationPrefsPatch {
  toasts?: boolean;
  sound?: boolean;
  desktop?: DesktopAlerts;
  quietHours?: Partial<QuietHours>;
  suggestions?: SuggestionFrequency;
}

export function applyNotificationPrefsPatch(
  prefs: OttoNotificationPrefs,
  patch: OttoNotificationPrefsPatch,
): OttoNotificationPrefs {
  return {
    toasts: patch.toasts ?? prefs.toasts,
    sound: patch.sound ?? prefs.sound,
    desktop: patch.desktop ?? prefs.desktop,
    quietHours: { ...prefs.quietHours, ...patch.quietHours },
    suggestions: patch.suggestions ?? prefs.suggestions,
  };
}

/** `PATCH /v1/assistant/notifications` body: only the fields being changed. */
export function notificationPrefsPatchToWire(patch: OttoNotificationPrefsPatch): Partial<
  Omit<OttoNotificationPrefsWire, "quiet_hours">
> & {
  quiet_hours?: Partial<OttoNotificationPrefsWire["quiet_hours"]>;
} {
  const quiet = patch.quietHours;
  return {
    ...(patch.toasts !== undefined && { toasts: patch.toasts }),
    ...(patch.sound !== undefined && { sound: patch.sound }),
    ...(patch.desktop !== undefined && { desktop: patch.desktop }),
    ...(patch.suggestions !== undefined && { suggestions: patch.suggestions }),
    ...(quiet && {
      quiet_hours: {
        ...(quiet.enabled !== undefined && { enabled: quiet.enabled }),
        ...(quiet.startHour !== undefined && { start_hour: quiet.startHour }),
        ...(quiet.endHour !== undefined && { end_hour: quiet.endHour }),
        ...(quiet.timezone !== undefined && { timezone: quiet.timezone }),
      },
    }),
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
  const { day, hour } = dayAndHourIn(quietHours.timezone ?? DEFAULT_TIMEZONE, now);
  const { startHour, endHour } = quietHours;
  // An overnight window's early hours belong to the day it started, so Monday 03:00 in a
  // 22:00–06:00 window is still Sunday's, which is the weekend.
  const shiftDay = startHour > endHour && hour < endHour ? (day + 6) % 7 : day;
  if (shiftDay === 0 || shiftDay === 6) return true;
  // Equal hours leave no working window; weekdays then never hold alerts. Settings can't
  // pick them, but Otto or the server could store them.
  if (startHour === endHour) return false;
  const working =
    startHour < endHour ? hour >= startHour && hour < endHour : hour >= startHour || hour < endHour;
  return !working;
}

export interface OttoNotification {
  kind: "needs_you" | "from_otto";
  key: string;
  /** Notification tag. A session's approval shares the session's own tag, so the browser shows
   * one banner for it whichever path alerts first. */
  tag: string;
  title: string;
  body: string;
  href: string;
}

/**
 * What this person has already been told, shared by every tab, window and reload. Items and
 * Otto's messages are kept by key with when each was last listed, so a window planning from an
 * older fetch can't bring back something already told. Entries expire and are capped.
 */
export interface OttoSeenRecord {
  notified: Readonly<Record<string, number>>;
}

export const EMPTY_SEEN_RECORD: OttoSeenRecord = { notified: {} };

export interface OttoSnapshot {
  /** Null when the Needs-you list couldn't be read; Otto's own messages still notify. */
  items: readonly NeedsYouItem[] | null;
  /** Identifies Otto's newest unread message, or null when nothing is unread. */
  unreadKey: string | null;
  /** First line of Otto's newest unread message, when the server sends one. */
  unreadPreview: string | null;
}

/** Something listed again within this long counts as already notified. */
export const NOTIFIED_TTL_MS = 30 * 24 * 60 * 60 * 1000;
/** Most keys remembered; the least recently listed are forgotten first. */
export const NOTIFIED_CAP = 500;
/** More new items than this at once become one summary instead of a burst. */
export const BURST_LIMIT = 3;

/** A short, stable hash, so a changed ask gets its own notification tag. */
function shortHash(text: string): string {
  let hash = 5381;
  for (let index = 0; index < text.length; index += 1) {
    hash = (hash * 33 + text.charCodeAt(index)) >>> 0;
  }
  return hash.toString(36);
}

/** A changed title means a changed ask, so it notifies again. */
function itemKey(item: NeedsYouItem): string {
  return `item:${item.id}:${shortHash(item.title)}`;
}

function fromOttoKey(unreadKey: string): string {
  return `otto:${shortHash(unreadKey)}`;
}

function itemTag(item: NeedsYouItem, key: string): string {
  return item.kind === "approval" && item.refs.sessionId !== null
    ? `omnigent:session:${item.refs.sessionId}`
    : `omnigent:otto:${key}`;
}

export const OTTO_PAGE_PATH = "/otto";
const FROM_OTTO_FALLBACK = "Otto has something for you.";
/** The longest "From Otto" body, as the server caps its preview. */
export const FROM_OTTO_BODY_MAX = 140;

/** The preview's first line, cut to `FROM_OTTO_BODY_MAX` characters. */
function fromOttoBody(preview: string | null): string {
  const line =
    preview
      ?.split(/\r?\n/)
      .find((part) => part.trim() !== "")
      ?.trim() ?? "";
  if (line === "") return FROM_OTTO_FALLBACK;
  const chars = [...line];
  return chars.length > FROM_OTTO_BODY_MAX
    ? `${chars.slice(0, FROM_OTTO_BODY_MAX - 1).join("")}…`
    : line;
}

/** Identifies Otto's newest unread message: by id when the server sends one, else by its text. */
export function unreadKeyOf(status: {
  unread: boolean;
  unreadItemId: string | null;
  unreadPreview: string | null;
}): string | null {
  if (!status.unread) return null;
  return status.unreadItemId !== null
    ? `item:${status.unreadItemId}`
    : `preview:${status.unreadPreview ?? ""}`;
}

function pruneNotified(notified: Record<string, number>, nowMs: number): Record<string, number> {
  const kept = Object.entries(notified)
    .filter(([, seenMs]) => nowMs - seenMs < NOTIFIED_TTL_MS)
    .sort((a, b) => b[1] - a[1])
    .slice(0, NOTIFIED_CAP);
  return Object.fromEntries(kept);
}

export interface OttoPlan {
  record: OttoSeenRecord;
  /** Snoozes still pending; ended ones that came back are dropped. */
  snoozed: Record<string, number>;
  notifications: OttoNotification[];
}

/**
 * What to notify for one new snapshot, and what to keep.
 *
 * With no record yet (a first visit), everything already there counts as seen. `viewingOtto`
 * means the person is looking at Otto's page in some window: new things count as seen and
 * nothing fires. `snoozed` holds the snoozes made on this device, by item id, ending at ms.
 */
export function planOttoNotifications(
  record: OttoSeenRecord | null,
  snapshot: OttoSnapshot,
  {
    quiet,
    viewingOtto,
    nowMs,
    snoozed: snoozedIn = {},
  }: { quiet: boolean; viewingOtto: boolean; nowMs: number; snoozed?: Record<string, number> },
): OttoPlan {
  const snoozed = new Map(Object.entries(snoozedIn));
  if (record === null) {
    const notified: Record<string, number> = {};
    for (const item of snapshot.items ?? []) notified[itemKey(item)] = nowMs;
    if (snapshot.unreadKey !== null) notified[fromOttoKey(snapshot.unreadKey)] = nowMs;
    return { record: { notified }, snoozed: Object.fromEntries(snoozed), notifications: [] };
  }

  const notified: Record<string, number> = { ...record.notified };
  const ready: { item: NeedsYouItem; key: string }[] = [];
  for (const item of snapshot.items ?? []) {
    const key = itemKey(item);
    const snoozeEndsMs = snoozed.get(item.id);
    const snoozeEnded = snoozeEndsMs !== undefined && snoozeEndsMs <= nowMs;
    const isNew = notified[key] === undefined || snoozeEnded;
    if (!isNew || viewingOtto) {
      notified[key] = nowMs;
      if (snoozeEnded) snoozed.delete(item.id);
      continue;
    }
    // A reminder, or a snooze ending, is a time the person chose, so quiet hours don't hold it.
    if (quiet && item.kind !== "reminder" && !snoozeEnded) continue;
    notified[key] = nowMs;
    if (snoozeEnded) snoozed.delete(item.id);
    ready.push({ item, key });
  }

  const notifications: OttoNotification[] =
    ready.length > BURST_LIMIT
      ? [
          {
            kind: "needs_you",
            key: `summary:${nowMs}`,
            tag: `omnigent:otto:summary:${nowMs}`,
            title: `Otto · ${ready.length} things need you`,
            body: `${ready[0].item.title}; ${ready[1].item.title} and more`,
            href: OTTO_PAGE_PATH,
          },
        ]
      : ready.map(({ item, key }) => ({
          kind: "needs_you",
          key,
          tag: itemTag(item, key),
          title: `Otto · ${item.title}`,
          body: item.where ?? "Needs you",
          href: item.href ?? OTTO_PAGE_PATH,
        }));

  // A new unread message from Otto waits through quiet hours, since it stays unseen until then.
  if (snapshot.unreadKey !== null) {
    const key = fromOttoKey(snapshot.unreadKey);
    if (notified[key] !== undefined || viewingOtto) {
      notified[key] = nowMs;
    } else if (!quiet) {
      notified[key] = nowMs;
      notifications.push({
        kind: "from_otto",
        key,
        tag: `omnigent:otto:${key}`,
        title: "Otto",
        body: fromOttoBody(snapshot.unreadPreview),
        href: OTTO_PAGE_PATH,
      });
    }
  }

  const liveSnoozes = Object.fromEntries(
    [...snoozed].filter(([, untilMs]) => nowMs - untilMs < NOTIFIED_TTL_MS),
  );
  return {
    record: { notified: pruneNotified(notified, nowMs) },
    snoozed: liveSnoozes,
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
