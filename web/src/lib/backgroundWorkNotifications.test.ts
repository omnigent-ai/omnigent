import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

import {
  HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY,
  isHeldForBackgroundWork,
  readHoldNotificationsForBackgroundWork,
  useHoldNotificationsForBackgroundWork,
  writeHoldNotificationsForBackgroundWork,
} from "./backgroundWorkNotifications";

afterEach(() => {
  vi.restoreAllMocks();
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

  it("reports a refused save and keeps the stored value", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    expect(writeHoldNotificationsForBackgroundWork(true)).toBe(false);
    expect(readHoldNotificationsForBackgroundWork()).toBe(false);
  });

  it("re-renders subscribers on a save here or in another tab", () => {
    const { result } = renderHook(() => useHoldNotificationsForBackgroundWork());
    expect(result.current).toBe(false);

    act(() => {
      writeHoldNotificationsForBackgroundWork(true);
    });
    expect(result.current).toBe(true);

    act(() => {
      localStorage.removeItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY);
      window.dispatchEvent(
        new StorageEvent("storage", { key: HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY }),
      );
    });
    expect(result.current).toBe(false);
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
