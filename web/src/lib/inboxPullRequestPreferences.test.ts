// The Inbox Pull requests tab's stored session filter, the one choice with its own parser.
import { afterEach, describe, expect, it } from "vitest";

import { inboxPullRequestSessionPreference } from "./inboxPullRequestPreferences";

afterEach(() => {
  localStorage.clear();
});

describe("inboxPullRequestSessionPreference", () => {
  it("reads a blank stored session as every session", () => {
    // Catches a hand-edited blank value filtering the tab to a session that can't exist.
    localStorage.setItem(inboxPullRequestSessionPreference.storageKey, "  ");
    expect(inboxPullRequestSessionPreference.read()).toBe("");
  });
});
