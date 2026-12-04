import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EMPTY_SEEN_RECORD } from "./ottoNotifications";
import {
  SEEN_STORAGE_KEY,
  VIEWING_STALE_MS,
  VIEWING_STORAGE_KEY,
  anotherWindowViewing,
  markThisWindowViewing,
  readSeenRecord,
  readSnoozes,
  recordSnooze,
  resetSeenStoreForTests,
  withNotifyLock,
  writeSeenRecord,
} from "./ottoSeenStore";

beforeEach(() => resetSeenStoreForTests());

afterEach(() => {
  window.localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Otto's seen record", () => {
  it("is empty on a first visit and round-trips through storage", () => {
    expect(readSeenRecord()).toBeNull();
    const record = { notified: { "item:T-1:abc": 5 } };
    writeSeenRecord(record);
    expect(readSeenRecord()).toEqual(record);
  });

  it("reads a damaged record as empty, not as a first visit, so nothing waiting is swallowed", () => {
    window.localStorage.setItem(SEEN_STORAGE_KEY, "{not json");
    expect(readSeenRecord()).toEqual(EMPTY_SEEN_RECORD);
    window.localStorage.setItem(SEEN_STORAGE_KEY, JSON.stringify({ notified: { x: "y" } }));
    expect(readSeenRecord()).toEqual(EMPTY_SEEN_RECORD);
  });

  it("keeps a record in this window's memory when storage can't be written", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    const record = { notified: { "item:T-1:abc": 5 } };
    writeSeenRecord(record);
    // Reads now come from memory, not from the stale or empty storage.
    expect(readSeenRecord()).toEqual(record);
  });

  it("keeps a record in this window's memory when storage can't be read", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(readSeenRecord()).toBeNull();
    writeSeenRecord({ notified: { a: 1 } });
    expect(readSeenRecord()).toEqual({ notified: { a: 1 } });
  });

  it("keeps snoozes apart from the record, so a snooze doesn't end a first visit", async () => {
    await recordSnooze("T-1", 1_000);
    expect(readSnoozes()).toEqual({ "T-1": 1_000 });
    expect(readSeenRecord()).toBeNull();
  });
});

describe("windows looking at Otto", () => {
  it("sees another window's recent beat, and forgets it once stale or cleared", () => {
    window.localStorage.setItem(VIEWING_STORAGE_KEY, JSON.stringify({ other: 1_000 }));
    expect(anotherWindowViewing(1_000 + VIEWING_STALE_MS - 1)).toBe(true);
    expect(anotherWindowViewing(1_000 + VIEWING_STALE_MS)).toBe(false);
    window.localStorage.setItem(VIEWING_STORAGE_KEY, JSON.stringify({}));
    expect(anotherWindowViewing(1_000)).toBe(false);
  });

  it("doesn't count this window's own beat", () => {
    markThisWindowViewing(true, 5_000);
    expect(anotherWindowViewing(5_000)).toBe(false);
    markThisWindowViewing(false, 6_000);
    expect(JSON.parse(window.localStorage.getItem(VIEWING_STORAGE_KEY) ?? "{}")).toEqual({});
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
