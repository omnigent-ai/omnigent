// When a pull request's details read its review threads: only while something shown lists
// them, since each read asks the host for every thread and its first replies.

import { githubPollFocus } from "@/lib/githubPollFocus";
import { githubPollIdle } from "@/lib/githubPollIdle";
import {
  pacedPollInterval,
  SELECTED_PULL_REQUEST_BUDGET_POLL_MS,
  type PolledQuery,
} from "@/lib/pullRequestPolling";
import type { PullRequestSubtab } from "@/shell/pullRequestPanelView";

export interface ReviewThreadReadInputs {
  /** The details are on screen, not a hidden tab. */
  active: boolean;
  tab: PullRequestSubtab;
  /** The new pull request page, whose Overview and Comments list threads too. */
  newPage: boolean;
  /** The host or this Mac can read them. */
  readable: boolean;
  hasPr: boolean;
}

/** Changes always lists threads; on the new page, so do Overview's activity and Comments. */
export function reviewThreadsWanted({
  active,
  tab,
  newPage,
  readable,
  hasPr,
}: ReviewThreadReadInputs): boolean {
  if (!active || !readable || !hasPr) return false;
  if (tab === "changes") return true;
  return newPage && (tab === "summary" || tab === "comments");
}

/** How often review threads poll with `github_read_budget` off. */
export const REVIEW_THREADS_POLL_MS = 10_000;
/** With it on, the new page's backstop: a change to the PR reads its threads sooner. */
export const REVIEW_THREADS_BACKSTOP_MS = 5 * 60_000;

/**
 * When review threads next poll: every 10 s with `github_read_budget` off; with it on, every
 * `budgetMs`, slower in an idle window and not at all in one left unfocused.
 */
export function reviewThreadsPollInterval(
  query: PolledQuery,
  readBudget: boolean,
  budgetMs: number = SELECTED_PULL_REQUEST_BUDGET_POLL_MS,
  pacing: Parameters<typeof pacedPollInterval>[3] = {},
): number | false {
  if (!readBudget) {
    // A hold made while the budget was on must not read after it turns off.
    (pacing.focus ?? githubPollFocus).forget(query);
    (pacing.idle ?? githubPollIdle).forget(query);
    return REVIEW_THREADS_POLL_MS;
  }
  return pacedPollInterval(query, budgetMs, null, { ...pacing, idlePaced: true });
}
