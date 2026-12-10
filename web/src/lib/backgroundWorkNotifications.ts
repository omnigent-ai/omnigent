// Per-device preference that holds turn-end notifications and unread state while a
// session's background work (`background_work_running`) outlives its turn.
// Off by default; approvals, questions and failures are never held.

import { createStoredPreference } from "./storedChoicePreference";

export const HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY =
  "omnigent:hold-notifications-for-background-work";

const holdPreference = createStoredPreference<boolean>(
  HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY,
  (stored) => (stored === "true" ? true : undefined),
  false,
);

/** Whether notifications wait for a session's background work to finish. */
export const readHoldNotificationsForBackgroundWork = holdPreference.read;

/** Persist the preference, clearing the key for the default; false if storage refused it. */
export const writeHoldNotificationsForBackgroundWork = holdPreference.write;

/** Subscribe to changes from this tab or another; returns the unsubscribe. */
export const subscribeHoldNotificationsForBackgroundWork = holdPreference.subscribe;

/** The preference, re-rendering the caller when it changes. */
export const useHoldNotificationsForBackgroundWork = holdPreference.use;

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
