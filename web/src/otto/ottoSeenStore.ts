// What Otto has already told this person, shared by every tab and window of this app through
// localStorage, plus the snoozes made here, which windows are looking at Otto, and the lock
// that lets only one window deliver at a time. Where storage can't be used, each window keeps
// its own copy in memory, so Otto still notifies, at worst once per window.
import { EMPTY_SEEN_RECORD, type OttoSeenRecord } from "./ottoNotifications";

export const SEEN_STORAGE_KEY = "omnigent:otto-notified:v2";
export const SNOOZE_STORAGE_KEY = "omnigent:otto-snoozed:v1";
export const VIEWING_STORAGE_KEY = "omnigent:otto-viewing:v1";
export const ZONE_SENT_STORAGE_KEY = "omnigent:otto-zone-sent:v1";
const NOTIFY_LOCK = "omnigent:otto-notify";
/** A window that last said it was looking at Otto longer ago than this has stopped. */
export const VIEWING_STALE_MS = 45_000;

let storageUsable = true;
let memoryRecord: OttoSeenRecord | null = null;
let memorySnoozes: Record<string, number> = {};
const windowId = Math.random().toString(36).slice(2);

function isNumberRecord(value: unknown): value is Record<string, number> {
  return (
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.values(value).every((entry) => typeof entry === "number")
  );
}

/** The stored JSON at `key`: undefined when absent, null when unreadable, else the value. */
function readStored(key: string): unknown {
  if (!storageUsable) return undefined;
  try {
    const raw = window.localStorage.getItem(key);
    if (raw === null) return undefined;
    try {
      return JSON.parse(raw) as unknown;
    } catch {
      return null;
    }
  } catch {
    storageUsable = false;
    return undefined;
  }
}

function writeStored(key: string, value: unknown): void {
  if (!storageUsable) return;
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // A failed write would make every later read stale, so switch to this window's memory.
    storageUsable = false;
  }
}

/**
 * Null on a first visit, which counts what's already there as seen. A record that can't be
 * read counts as empty instead, so nothing waiting is swallowed.
 */
export function readSeenRecord(): OttoSeenRecord | null {
  const stored = readStored(SEEN_STORAGE_KEY);
  if (stored === undefined) return memoryRecord;
  if (
    stored !== null &&
    typeof stored === "object" &&
    isNumberRecord((stored as OttoSeenRecord).notified)
  ) {
    return { notified: (stored as OttoSeenRecord).notified };
  }
  return memoryRecord ?? EMPTY_SEEN_RECORD;
}

export function writeSeenRecord(record: OttoSeenRecord): void {
  memoryRecord = record;
  writeStored(SEEN_STORAGE_KEY, record);
}

export function readSnoozes(): Record<string, number> {
  const stored = readStored(SNOOZE_STORAGE_KEY);
  return isNumberRecord(stored) ? stored : memorySnoozes;
}

export function writeSnoozes(snoozes: Record<string, number>): void {
  memorySnoozes = snoozes;
  writeStored(SNOOZE_STORAGE_KEY, snoozes);
}

/** Runs `work` while no other tab or window of this app is changing what Otto has told. */
export async function withNotifyLock(work: () => void): Promise<void> {
  const locks = typeof navigator !== "undefined" ? navigator.locks : undefined;
  if (locks && typeof locks.request === "function") {
    await locks.request(NOTIFY_LOCK, async () => work());
    return;
  }
  // Without Web Locks (only very old browsers), windows may each deliver once.
  work();
}

/** Remember a snooze made here, so the item notifies when it comes back, even in quiet hours. */
export function recordSnooze(itemId: string, untilMs: number): Promise<void> {
  return withNotifyLock(() => writeSnoozes({ ...readSnoozes(), [itemId]: untilMs }));
}

/** Say whether this window is looking at Otto's page, so other windows hold their alerts. */
export function markThisWindowViewing(viewing: boolean, nowMs: number): void {
  const stored = readStored(VIEWING_STORAGE_KEY);
  const others = Object.entries(isNumberRecord(stored) ? stored : {}).filter(
    ([id]) => id !== windowId,
  );
  writeStored(
    VIEWING_STORAGE_KEY,
    Object.fromEntries(viewing ? [...others, [windowId, nowMs]] : others),
  );
}

/** Whether any other window said it's looking at Otto's page within the last few seconds. */
export function anotherWindowViewing(nowMs: number): boolean {
  const stored = readStored(VIEWING_STORAGE_KEY);
  if (!isNumberRecord(stored)) return false;
  return Object.entries(stored).some(
    ([id, beatMs]) => id !== windowId && nowMs - beatMs < VIEWING_STALE_MS,
  );
}

/** Whether this browser has already sent its time zone for quiet hours. */
export function zoneAlreadySent(): boolean {
  return readStored(ZONE_SENT_STORAGE_KEY) === true;
}

export function markZoneSent(): void {
  writeStored(ZONE_SENT_STORAGE_KEY, true);
}

/** Forget this window's storage problems and memory, for tests. */
export function resetSeenStoreForTests(): void {
  storageUsable = true;
  memoryRecord = null;
  memorySnoozes = {};
}
