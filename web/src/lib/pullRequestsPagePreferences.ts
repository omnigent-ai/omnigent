// Per-device choices for the Pull requests page: which PRs it lists and how it
// groups and orders them. Each falls back to its default when the stored value names none.

import {
  NATURAL_DIRECTIONS,
  type PullRequestListDirection,
  type PullRequestListOrder,
} from "@/lib/pullRequestListPreferences";
import { createStoredChoicePreference, createStoredPreference } from "@/lib/storedChoicePreference";

/** Open includes drafts and PRs whose state no host has reported yet. */
export type PullRequestsPageStateFilter = "open" | "merged" | "closed" | "all";
export type PullRequestsPageGrouping = "follow_up" | "repository" | "session" | "none";
/** "waiting" is how long the PR's sessions have been stopped or idle. */
export type PullRequestsPageOrder =
  "waiting" | Extract<PullRequestListOrder, "updated" | "number" | "title" | "repository">;

export const PULL_REQUESTS_PAGE_STATE_FILTERS: readonly PullRequestsPageStateFilter[] = [
  "open",
  "merged",
  "closed",
  "all",
];
export const PULL_REQUESTS_PAGE_GROUPINGS: readonly PullRequestsPageGrouping[] = [
  "follow_up",
  "repository",
  "session",
  "none",
];
export const PULL_REQUESTS_PAGE_ORDERS: readonly PullRequestsPageOrder[] = [
  "waiting",
  "updated",
  "number",
  "title",
  "repository",
];
const DIRECTIONS: readonly PullRequestListDirection[] = ["ascending", "descending"];

/** Longest waiting first; the rest as the Pull Requests list orders them. */
export const PULL_REQUESTS_PAGE_NATURAL_DIRECTIONS: Record<
  PullRequestsPageOrder,
  PullRequestListDirection
> = {
  waiting: "descending",
  updated: NATURAL_DIRECTIONS.updated,
  number: NATURAL_DIRECTIONS.number,
  title: NATURAL_DIRECTIONS.title,
  repository: NATURAL_DIRECTIONS.repository,
};

export const pullRequestsPageStateFilterPreference = createStoredChoicePreference(
  "omnigent:pull-requests-state",
  PULL_REQUESTS_PAGE_STATE_FILTERS,
  "open",
);

export const pullRequestsPageGroupingPreference = createStoredChoicePreference(
  "omnigent:pull-requests-grouping",
  PULL_REQUESTS_PAGE_GROUPINGS,
  "follow_up",
);

export const pullRequestsPageOrderPreference = createStoredChoicePreference(
  "omnigent:pull-requests-order",
  PULL_REQUESTS_PAGE_ORDERS,
  "waiting",
);

export const pullRequestsPageDirectionPreference = createStoredChoicePreference(
  "omnigent:pull-requests-direction",
  DIRECTIONS,
  PULL_REQUESTS_PAGE_NATURAL_DIRECTIONS.waiting,
);

export const pullRequestsPageIncludeArchivedPreference = createStoredPreference<boolean>(
  "omnigent:pull-requests-include-archived",
  (stored) => (stored === "true" ? true : stored === "false" ? false : undefined),
  false,
);

/** A session id, or "" for every session. A session no longer listed is ignored by the page. */
export const pullRequestsPageSessionPreference = createStoredPreference<string>(
  "omnigent:pull-requests-session",
  (stored) => stored.trim() || undefined,
  "",
);
