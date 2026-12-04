// The record of what Otto has already told this person, shared by every tab and window of
// this app through localStorage, and the lock that lets only one of them deliver at a time.
import { EMPTY_SEEN_RECORD, type OttoSeenRecord } from "./ottoNotifications";

export const SEEN_STORAGE_KEY = "omnigent:otto-notified:v1";
const NOTIFY_LOCK = "omnigent:otto-notify";

function isNumberRecord(value: unknown): value is Record<string, number> {
  return (
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.values(value).every((entry) => typeof entry === "number")
  );
}

/** Null on a first visit, or when the stored record is unreadable. */
export function readSeenRecord(): OttoSeenRecord | null {
  try {
    const raw = window.localStorage.getItem(SEEN_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<OttoSeenRecord>;
    if (!isNumberRecord(parsed.notified) || !isNumberRecord(parsed.snoozed)) return null;
    const fromOtto = typeof parsed.fromOtto === "string" ? parsed.fromOtto : null;
    return { notified: parsed.notified, fromOtto, snoozed: parsed.snoozed };
  } catch {
    return null;
  }
}

export function writeSeenRecord(record: OttoSeenRecord): void {
  try {
    window.localStorage.setItem(SEEN_STORAGE_KEY, JSON.stringify(record));
  } catch {
    // Without storage, each window keeps notifying from its own first look.
  }
}

/** Remember a snooze made here, so the item notifies when it comes back, even in quiet hours. */
export function recordSnooze(itemId: string, untilMs: number): void {
  const record = readSeenRecord() ?? EMPTY_SEEN_RECORD;
  writeSeenRecord({ ...record, snoozed: { ...record.snoozed, [itemId]: untilMs } });
}

/** Runs `work` while no other tab or window of this app is delivering Otto's notifications. */
export async function withNotifyLock(work: () => void): Promise<void> {
  const locks = typeof navigator !== "undefined" ? navigator.locks : undefined;
  if (locks && typeof locks.request === "function") {
    await locks.request(NOTIFY_LOCK, async () => work());
    return;
  }
  work();
}
