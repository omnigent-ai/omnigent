import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_INBOX_FILTER,
  DEFAULT_INBOX_PROJECT_FILTER,
  NO_PROJECT_KEY,
  passesProjectFilter,
  readInboxFilter,
  readInboxProjectFilter,
  writeInboxFilter,
  writeInboxProjectFilter,
  type InboxProjectFilter,
} from "./inboxFilterPreferences";

afterEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("inboxFilterPreferences", () => {
  it('defaults to "all" when nothing is stored', () => {
    expect(DEFAULT_INBOX_FILTER).toBe("all");
    expect(readInboxFilter()).toBe("all");
  });

  it("round-trips every filter value", () => {
    for (const filter of ["all", "unread", "awaiting"] as const) {
      writeInboxFilter(filter);
      expect(readInboxFilter()).toBe(filter);
    }
  });

  it("falls back to the default for an unknown stored value", () => {
    // A tab this build doesn't render would leave the viewer on an empty list.
    localStorage.setItem("omnigent:inbox-filter", "mentions");
    expect(readInboxFilter()).toBe("all");
  });

  it("falls back to the default when storage throws", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(readInboxFilter()).toBe("all");
  });
});

describe("inbox project filter", () => {
  const exclude = (...projects: string[]): InboxProjectFilter => ({ mode: "exclude", projects });
  const include = (...projects: string[]): InboxProjectFilter => ({ mode: "include", projects });

  it("lists everything while no project is chosen", () => {
    expect(readInboxProjectFilter()).toEqual(DEFAULT_INBOX_PROJECT_FILTER);
    expect(passesProjectFilter(DEFAULT_INBOX_PROJECT_FILTER, "Anything")).toBe(true);
    expect(passesProjectFilter(include(), "Anything")).toBe(true);
  });

  it("hides chosen projects in exclude mode and keeps the rest", () => {
    expect(passesProjectFilter(exclude("Noisy"), "Noisy")).toBe(false);
    expect(passesProjectFilter(exclude("Noisy"), "Mine")).toBe(true);
    expect(passesProjectFilter(exclude(NO_PROJECT_KEY), NO_PROJECT_KEY)).toBe(false);
  });

  it("keeps only chosen projects in include mode", () => {
    expect(passesProjectFilter(include("Mine"), "Mine")).toBe(true);
    expect(passesProjectFilter(include("Mine"), "Noisy")).toBe(false);
    expect(passesProjectFilter(include("Mine"), NO_PROJECT_KEY)).toBe(false);
  });

  it("round-trips through storage", () => {
    writeInboxProjectFilter(include("Mine", NO_PROJECT_KEY));
    expect(readInboxProjectFilter()).toEqual(include("Mine", NO_PROJECT_KEY));
  });

  it.each([
    ["not json"],
    ['{"mode":"other","projects":[]}'],
    ['{"mode":"include","projects":[1]}'],
  ])("ignores unusable stored value %s", (raw) => {
    localStorage.setItem("omnigent:inbox-project-filter", raw);
    expect(readInboxProjectFilter()).toEqual(DEFAULT_INBOX_PROJECT_FILTER);
  });
});
