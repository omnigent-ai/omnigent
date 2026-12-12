// Per-device choices for the Inbox's Pull requests tab: which PRs it lists and how it
// groups and orders them. Each falls back to its default when the stored value names none.

import {
  NATURAL_DIRECTIONS,
  type PullRequestListDirection,
  type PullRequestListOrder,
} from "@/lib/pullRequestListPreferences";
import { createStoredChoicePreference, createStoredPreference } from "@/lib/storedChoicePreference";

/** Open includes drafts and PRs whose state no host has reported yet. */
export type InboxPullRequestStateFilter = "open" | "merged" | "closed" | "all";
export type InboxPullRequestGrouping = "follow_up" | "repository" | "session" | "none";
/** "waiting" is how long the PR's sessions have been stopped or idle. */
export type InboxPullRequestOrder =
  "waiting" | Extract<PullRequestListOrder, "updated" | "number" | "title" | "repository">;

export const INBOX_PULL_REQUEST_STATE_FILTERS: readonly InboxPullRequestStateFilter[] = [
  "open",
  "merged",
  "closed",
  "all",
];
export const INBOX_PULL_REQUEST_GROUPINGS: readonly InboxPullRequestGrouping[] = [
  "follow_up",
  "repository",
  "session",
  "none",
];
export const INBOX_PULL_REQUEST_ORDERS: readonly InboxPullRequestOrder[] = [
  "waiting",
  "updated",
  "number",
  "title",
  "repository",
];
const DIRECTIONS: readonly PullRequestListDirection[] = ["ascending", "descending"];

/** Longest waiting first; the rest as the Pull Requests list orders them. */
export const INBOX_PULL_REQUEST_NATURAL_DIRECTIONS: Record<
  InboxPullRequestOrder,
  PullRequestListDirection
> = {
  waiting: "descending",
  updated: NATURAL_DIRECTIONS.updated,
  number: NATURAL_DIRECTIONS.number,
  title: NATURAL_DIRECTIONS.title,
  repository: NATURAL_DIRECTIONS.repository,
};

export const inboxPullRequestStateFilterPreference = createStoredChoicePreference(
  "omnigent:inbox-pull-requests-state",
  INBOX_PULL_REQUEST_STATE_FILTERS,
  "open",
);

export const inboxPullRequestGroupingPreference = createStoredChoicePreference(
  "omnigent:inbox-pull-requests-grouping",
  INBOX_PULL_REQUEST_GROUPINGS,
  "follow_up",
);

export const inboxPullRequestOrderPreference = createStoredChoicePreference(
  "omnigent:inbox-pull-requests-order",
  INBOX_PULL_REQUEST_ORDERS,
  "waiting",
);

export const inboxPullRequestDirectionPreference = createStoredChoicePreference(
  "omnigent:inbox-pull-requests-direction",
  DIRECTIONS,
  INBOX_PULL_REQUEST_NATURAL_DIRECTIONS.waiting,
);

export const inboxPullRequestIncludeArchivedPreference = createStoredPreference<boolean>(
  "omnigent:inbox-pull-requests-include-archived",
  (stored) => (stored === "true" ? true : stored === "false" ? false : undefined),
  false,
);

/** A session id, or "" for every session. A session no longer listed is ignored by the tab. */
export const inboxPullRequestSessionPreference = createStoredPreference<string>(
  "omnigent:inbox-pull-requests-session",
  (stored) => stored.trim() || undefined,
  "",
);
