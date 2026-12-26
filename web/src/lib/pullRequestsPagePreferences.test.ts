// The Pull requests page's stored session filter, the one choice with its own parser.
import { afterEach, describe, expect, it } from "vitest";

import { pullRequestsPageSessionPreference } from "./pullRequestsPagePreferences";

afterEach(() => {
  localStorage.clear();
});

describe("pullRequestsPageSessionPreference", () => {
  it("reads a blank stored session as every session", () => {
    // Catches a hand-edited blank value filtering the page to a session that can't exist.
    localStorage.setItem(pullRequestsPageSessionPreference.storageKey, "  ");
    expect(pullRequestsPageSessionPreference.read()).toBe("");
  });
});
