import { afterEach, describe, expect, it } from "vitest";

import {
  HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY,
  isHeldForBackgroundWork,
  readHoldNotificationsForBackgroundWork,
  writeHoldNotificationsForBackgroundWork,
} from "./backgroundWorkNotifications";

afterEach(() => {
  localStorage.removeItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY);
});

describe("hold notifications for background work preference", () => {
  it("is off by default and persists on, clearing the key when turned off", () => {
    expect(readHoldNotificationsForBackgroundWork()).toBe(false);

    expect(writeHoldNotificationsForBackgroundWork(true)).toBe(true);
    expect(localStorage.getItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY)).toBe("true");
    expect(readHoldNotificationsForBackgroundWork()).toBe(true);

    expect(writeHoldNotificationsForBackgroundWork(false)).toBe(true);
    expect(localStorage.getItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY)).toBeNull();
  });

  it("holds only a session whose background work runs past a turn that did not fail", () => {
    const busy = { background_work_running: true, status: "idle" };
    expect(isHeldForBackgroundWork(busy)).toBe(false);

    writeHoldNotificationsForBackgroundWork(true);
    expect(isHeldForBackgroundWork(busy)).toBe(true);
    expect(isHeldForBackgroundWork({ ...busy, background_work_running: false })).toBe(false);
    expect(isHeldForBackgroundWork({ status: "idle" })).toBe(false);
    expect(isHeldForBackgroundWork({ ...busy, status: "failed" })).toBe(false);
  });
});
