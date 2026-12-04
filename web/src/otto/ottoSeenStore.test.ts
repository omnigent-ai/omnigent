import { afterEach, describe, expect, it, vi } from "vitest";

import {
  SEEN_STORAGE_KEY,
  readSeenRecord,
  recordSnooze,
  withNotifyLock,
  writeSeenRecord,
} from "./ottoSeenStore";

afterEach(() => {
  window.localStorage.clear();
  vi.unstubAllGlobals();
});

describe("Otto's seen record", () => {
  it("is empty on a first visit and round-trips through storage", () => {
    expect(readSeenRecord()).toBeNull();
    const record = { notified: { "T-1:abc": 5 }, fromOtto: "item:m1", snoozed: {} };
    writeSeenRecord(record);
    expect(readSeenRecord()).toEqual(record);
  });

  it("treats an unreadable record as a first visit", () => {
    window.localStorage.setItem(SEEN_STORAGE_KEY, "{not json");
    expect(readSeenRecord()).toBeNull();
    window.localStorage.setItem(
      SEEN_STORAGE_KEY,
      JSON.stringify({ notified: { x: "y" }, snoozed: {} }),
    );
    expect(readSeenRecord()).toBeNull();
  });

  it("remembers a snooze made on this device", () => {
    recordSnooze("T-1", 1_000);
    expect(readSeenRecord()).toEqual({ notified: {}, fromOtto: null, snoozed: { "T-1": 1_000 } });
  });
});

describe("the notify lock", () => {
  it("runs through the browser's Web Locks, so one tab or window delivers at a time", async () => {
    const request = vi.fn(async (_name: string, work: () => Promise<void>) => work());
    vi.stubGlobal("navigator", { ...navigator, locks: { request } });
    const work = vi.fn();
    await withNotifyLock(work);
    expect(request).toHaveBeenCalledWith("omnigent:otto-notify", expect.any(Function));
    expect(work).toHaveBeenCalledTimes(1);
  });

  it("still runs where Web Locks aren't available", async () => {
    vi.stubGlobal("navigator", { ...navigator, locks: undefined });
    const work = vi.fn();
    await withNotifyLock(work);
    expect(work).toHaveBeenCalledTimes(1);
  });
});
