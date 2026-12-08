import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_SESSION_FILTER,
  readSessionFilter,
  writeSessionFilter,
  readSidebarOwnerFilter,
  writeSidebarOwnerFilter,
} from "./sessionFilterPreferences";

afterEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("sessionFilterPreferences", () => {
  it('defaults to "mine" when nothing is stored', () => {
    // A first-time viewer lands on their own sessions rather than the whole list.
    expect(DEFAULT_SESSION_FILTER).toBe("mine");
    expect(readSessionFilter(true)).toBe("mine");
  });

  it("round-trips every filter value", () => {
    for (const filter of ["all", "mine", "shared", "archived"] as const) {
      writeSessionFilter(filter);
      expect(readSessionFilter(true)).toBe(filter);
      expect(readSidebarOwnerFilter(true)).toBe(filter === "archived" ? "all" : filter);
    }
    // Migration and remount must not silently lose the owner scope on an archived view.
    for (const owner of ["mine", "shared", "all", "none"] as const) {
      writeSidebarOwnerFilter(owner);
      writeSessionFilter("archived");
      expect(readSidebarOwnerFilter(true)).toBe(owner);
      expect(readSessionFilter(true)).toBe("archived");
    }
  });

  it("falls back to the default for an unknown stored value", () => {
    // Guards against a hand-edited entry or a filter this build dropped:
    // scoping the list to a slice with no menu entry would strand the viewer.
    localStorage.setItem("omnigent:session-filter", "starred");
    expect(readSessionFilter(true)).toBe("mine");

    localStorage.setItem("omnigent:session-filter", "");
    expect(readSessionFilter(true)).toBe("mine");
  });

  it('ignores a stored "shared" on a single-user server', () => {
    // A loopback-only server drops "Shared with me" from the menu, so honoring
    // it would show an empty list the viewer has no control to leave.
    writeSessionFilter("shared");
    expect(readSessionFilter(false)).toBe("mine");
    // Still honored where the option exists.
    expect(readSessionFilter(true)).toBe("shared");
  });

  it("keeps the other filters on a single-user server", () => {
    writeSessionFilter("archived");
    expect(readSessionFilter(false)).toBe("archived");
  });

  it("never throws when storage is inaccessible", () => {
    // Private-mode / quota failures surface as throws from the Storage API.
    // Both helpers must swallow them — a broken preference must not break the
    // sidebar.
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota exceeded");
    });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("access denied");
    });
    expect(() => writeSessionFilter("mine")).not.toThrow();
    expect(readSessionFilter(true)).toBe("mine");
  });
});
