import { describe, expect, it } from "vitest";

import { confirmationInterval, IDLE_AFTER_MS, MINUTE_MS } from "./pacing";
import type { CatalogEntry, PullRequestMetadata } from "./types";

const HEAD = "a".repeat(40);
const ACTIVE = { visible: true, idleMs: 0 };
const IDLE = { visible: true, idleMs: IDLE_AFTER_MS };

function entryWith(data: Partial<PullRequestMetadata>): CatalogEntry {
  return {
    key: { pr: "https://github.com/example-org/example-repo/pull/7", reader: {} },
    data: {
      url: "https://github.com/example-org/example-repo/pull/7",
      repository: "example-org/example-repo",
      number: 7,
      ...data,
    },
    setAt: {},
    validators: {},
    confirmedAt: {},
    status: "found",
    lastUsedAt: 0,
  } as CatalogEntry;
}

const pending = { rollup: "pending" as const, headSha: HEAD };

describe("confirmationInterval", () => {
  it.each([
    ["an open pull request", { state: "OPEN" as const }, 15 * MINUTE_MS],
    ["one with no known state", {}, 15 * MINUTE_MS],
    ["a draft", { state: "OPEN" as const, isDraft: true }, 30 * MINUTE_MS],
    ["a closed one", { state: "CLOSED" as const }, null],
    ["a merged one", { state: "MERGED" as const }, null],
  ])("confirms %s on its own at its pace", (_name, data, interval) => {
    expect(confirmationInterval(entryWith(data), ACTIVE)).toBe(interval);
  });

  it("checks pending CI from 3 minutes, doubling to 15 while it stays pending", () => {
    const entry = entryWith({ state: "OPEN", ci: pending });
    expect([0, 1, 2, 3, 4].map((reads) => confirmationInterval(entry, ACTIVE, reads))).toEqual(
      [3, 6, 12, 15, 15].map((minutes) => minutes * MINUTE_MS),
    );
  });

  it("leaves an idle tab pending CI at its slowest, and the rest hourly", () => {
    expect(confirmationInterval(entryWith({ state: "OPEN" }), IDLE)).toBe(60 * MINUTE_MS);
    expect(confirmationInterval(entryWith({ state: "OPEN", ci: pending }), IDLE)).toBe(
      15 * MINUTE_MS,
    );
  });

  it.each(["CLOSED", "MERGED"] as const)(
    "never confirms a %s pull request on its own, even with CI still pending",
    (state) => {
      expect(confirmationInterval(entryWith({ state, ci: pending }), ACTIVE, 2)).toBeNull();
      expect(confirmationInterval(entryWith({ state, ci: pending }), IDLE)).toBeNull();
    },
  );

  it("never confirms a missing pull request on its own", () => {
    expect(confirmationInterval({ ...entryWith({}), status: "missing" }, ACTIVE)).toBeNull();
  });
});
