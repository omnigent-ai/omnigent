import { afterEach, describe, expect, it, vi } from "vitest";
import { FALLBACK_SERVER_INFO } from "./capabilities";
import {
  readSidebarArchived,
  readSidebarOwnerFilter,
  resolveSidebarOwnerFilter,
  writeSidebarArchived,
  writeSidebarOwnerFilter,
} from "./sessionFilterPreferences";

afterEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("sessionFilterPreferences", () => {
  function ownerWithDefault(all: boolean) {
    return resolveSidebarOwnerFilter(readSidebarOwnerFilter(true), {
      ...FALLBACK_SERVER_INFO,
      features: { sidebar_owner_filter_all_default: all },
    });
  }

  it.each([
    ["sidebar-owner", "mine", "mine"],
    ["sidebar-owner", "all", "all"],
    ["sidebar-owner", "shared", "shared"],
    ["sidebar-owner", "none", "all"],
    ["session-filter", "mine", "mine"],
    ["session-filter", "all", "all"],
    ["session-filter", "shared", "shared"],
    ["session-filter", "archived", "all"],
  ])("reads old %s=%s with either default", (key, value, expected) => {
    localStorage.setItem(`omnigent:${key}`, value);
    expect(ownerWithDefault(false)).toBe(expected);
    expect(ownerWithDefault(true)).toBe(value === "mine" ? "all" : expected);
    writeSidebarArchived(false);
    expect(ownerWithDefault(false)).toBe(expected);
    writeSidebarOwnerFilter("mine");
    expect(ownerWithDefault(true)).toBe("mine");
  });

  it("keeps legacy Others when Archived replaces the combined preference", () => {
    localStorage.setItem("omnigent:session-filter", "shared");
    writeSidebarArchived(true);
    expect(ownerWithDefault(true)).toBe("shared");
    expect(ownerWithDefault(false)).toBe("shared");
  });

  it.each([null, "mine", "all", "shared"] as const)("keeps %s on archive and rollback", (owner) => {
    if (owner) writeSidebarOwnerFilter(owner);
    expect(ownerWithDefault(true)).toBe(owner ?? "all");
    writeSidebarArchived(true);
    expect(readSidebarArchived()).toBe(true);
    expect(ownerWithDefault(false)).toBe(owner ?? "mine");
    writeSidebarArchived(false);
    expect(readSidebarOwnerFilter(true)).toBe(owner);
  });

  it('ignores a stored "shared" on a single-user server', () => {
    writeSidebarOwnerFilter("shared");
    expect(readSidebarOwnerFilter(false)).toBeNull();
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
    writeSidebarOwnerFilter("mine");
    writeSidebarArchived(true);
    expect(readSidebarOwnerFilter(true)).toBeNull();
    expect(readSidebarArchived()).toBe(false);
  });
});
