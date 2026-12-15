// The open PR's refresh choice: Standard by default, and the poll it picks with the read budget.

import { afterEach, describe, expect, it, vi } from "vitest";

import type * as CapabilitiesModule from "./capabilities";
import {
  SELECTED_PULL_REQUEST_BUDGET_POLL_MS,
  UNBUDGETED_SELECTED_PULL_REQUEST_POLL_MS,
} from "./pullRequestPolling";
import {
  PULL_REQUEST_REFRESH_STORAGE_KEY,
  pullRequestRefreshPreference,
  selectedPullRequestPollMs,
  type PullRequestRefreshChoice,
} from "./pullRequestRefreshPreference";

// The `github_read_budget` flag, read at each use.
const budget = vi.hoisted(() => ({ on: true }));
vi.mock("./capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  githubReadBudgetEnabled: () => budget.on,
}));

afterEach(() => {
  window.localStorage.clear();
  budget.on = true;
});

describe("pullRequestRefreshPreference", () => {
  it("is Standard until the user chooses, and keeps nothing stored for it", () => {
    expect(pullRequestRefreshPreference.read()).toBe("standard");
    pullRequestRefreshPreference.write("faster");
    expect(window.localStorage.getItem(PULL_REQUEST_REFRESH_STORAGE_KEY)).toBe("faster");
    expect(pullRequestRefreshPreference.read()).toBe("faster");
    pullRequestRefreshPreference.write("standard");
    expect(window.localStorage.getItem(PULL_REQUEST_REFRESH_STORAGE_KEY)).toBeNull();
  });
});

describe("selectedPullRequestPollMs", () => {
  it.each<[boolean, PullRequestRefreshChoice, number]>([
    [false, "standard", UNBUDGETED_SELECTED_PULL_REQUEST_POLL_MS],
    [false, "faster", UNBUDGETED_SELECTED_PULL_REQUEST_POLL_MS],
    [true, "standard", SELECTED_PULL_REQUEST_BUDGET_POLL_MS],
    [true, "faster", UNBUDGETED_SELECTED_PULL_REQUEST_POLL_MS],
  ])("with the read budget %s and refresh %s, polls every %i ms", (on, choice, interval) => {
    budget.on = on;
    pullRequestRefreshPreference.write(choice);
    expect(selectedPullRequestPollMs()).toBe(interval);
  });
});
