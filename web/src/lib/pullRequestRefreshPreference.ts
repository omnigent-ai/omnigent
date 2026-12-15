// How often the open pull request refreshes, per device, with `github_read_budget` on. Faster
// reads every 10 s as before the budget, and spends more of the host's GitHub API budget.

import { githubReadBudgetEnabled } from "./capabilities";
import {
  SELECTED_PULL_REQUEST_BUDGET_POLL_MS,
  UNBUDGETED_SELECTED_PULL_REQUEST_POLL_MS,
} from "./pullRequestPolling";
import { createStoredChoicePreference } from "./storedChoicePreference";

/** Persisted as the user's choice, so renaming one is a stored-preference migration. */
export const PULL_REQUEST_REFRESH_CHOICES = ["standard", "faster"] as const;

export type PullRequestRefreshChoice = (typeof PULL_REQUEST_REFRESH_CHOICES)[number];

export const PULL_REQUEST_REFRESH_STORAGE_KEY = "omnigent:pull-request-refresh";

export const pullRequestRefreshPreference = createStoredChoicePreference<PullRequestRefreshChoice>(
  PULL_REQUEST_REFRESH_STORAGE_KEY,
  PULL_REQUEST_REFRESH_CHOICES,
  "standard",
);

export const PULL_REQUEST_REFRESH_LABELS: Record<PullRequestRefreshChoice, string> = {
  standard: "Standard",
  faster: "Faster",
};

/** The open PR's poll in a session that tracks its PRs, before pausing and idle pacing. */
const PULL_REQUEST_REFRESH_MS: Record<PullRequestRefreshChoice, number> = {
  standard: SELECTED_PULL_REQUEST_BUDGET_POLL_MS,
  faster: UNBUDGETED_SELECTED_PULL_REQUEST_POLL_MS,
};

export function isPullRequestRefreshChoice(value: string): value is PullRequestRefreshChoice {
  return (PULL_REQUEST_REFRESH_CHOICES as readonly string[]).includes(value);
}

/** The open PR's base poll now: every 10 s with the read budget off, else the user's choice. */
export function selectedPullRequestPollMs(): number {
  return githubReadBudgetEnabled()
    ? PULL_REQUEST_REFRESH_MS[pullRequestRefreshPreference.read()]
    : UNBUDGETED_SELECTED_PULL_REQUEST_POLL_MS;
}
