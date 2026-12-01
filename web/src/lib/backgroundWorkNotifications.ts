// Per-device preference that holds turn-end notifications and unread state while a
// session's background work (`background_work_running`) outlives its turn.
// Off by default; approvals, questions and failures are never held.

import { useSyncExternalStore } from "react";

export const HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY =
  "omnigent:hold-notifications-for-background-work";

const listeners = new Set<() => void>();

function notifyListeners(): void {
  for (const listener of listeners) listener();
}

/** Whether notifications wait for a session's background work to finish. */
export function readHoldNotificationsForBackgroundWork(): boolean {
  if (typeof window === "undefined") return false;
  try {
    return window.localStorage.getItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY) === "on";
  } catch {
    return false;
  }
}

if (typeof window !== "undefined") {
  // Another tab's change applies here too, since each tab raises its own notifications.
  window.addEventListener("storage", (event) => {
    if (event.key === null || event.key === HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY) {
      notifyListeners();
    }
  });
}

/** Persist the preference, clearing the key for the default; false if storage refused it. */
export function writeHoldNotificationsForBackgroundWork(enabled: boolean): boolean {
  if (typeof window === "undefined") return false;
  try {
    if (enabled) {
      window.localStorage.setItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY, "on");
    } else {
      window.localStorage.removeItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY);
    }
  } catch {
    return false;
  }
  notifyListeners();
  return true;
}

/** Subscribe to preference changes from this tab or another; returns the unsubscribe. */
export function subscribeHoldNotificationsForBackgroundWork(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** The preference, re-rendering the caller when it changes. */
export function useHoldNotificationsForBackgroundWork(): boolean {
  return useSyncExternalStore(
    subscribeHoldNotificationsForBackgroundWork,
    readHoldNotificationsForBackgroundWork,
    () => false,
  );
}

/** Held: the setting is on and background work outlives a turn that did not fail. */
export function isHeldForBackgroundWork(row: {
  background_work_running?: boolean;
  status?: string;
}): boolean {
  return (
    row.background_work_running === true &&
    row.status !== "failed" &&
    readHoldNotificationsForBackgroundWork()
  );
}
