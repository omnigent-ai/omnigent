// Whether a pull request tab shows the session's list beside the pull request it opened. A PR
// opened from the list shows full width; the list shows only once the person shows it in that
// tab, and then stays shown there whichever PR the tab moves to. Other tabs keep their own.

import { create } from "zustand";

import type { PullRequestsTarget, ShowPullRequestsOptions } from "@/shell/FileViewerContext";

/** The tabs whose list the person showed, by {@link tabKey}. */
const useListShownTabs = create<Record<string, true>>(() => ({}));

const tabKey = (sessionId: string, tabId: string) => `${sessionId}\u0000${tabId}`;

/** The one linked PR, or null with none or several. */
export function onlyLinkedPullRequest(linkedUrls: readonly string[]): string | null {
  return linkedUrls.length === 1 ? linkedUrls[0]! : null;
}

/** Which pull requests a session shows: its own only, or with ones its sub-agents linked. */
export interface SessionPullRequestsScope {
  /** Some of the PRs came from sub-agents, so the session's list is what shows them. */
  includesSubAgent?: boolean;
}

/**
 * What showing a session's pull requests opens: its one PR on Overview, with the list folded
 * beside it, where it has just one of its own; otherwise all of them, sub-agents' included.
 */
export function sessionPullRequestsTarget(
  linkedUrls: readonly string[],
  scope: SessionPullRequestsScope = {},
): PullRequestsTarget {
  const only = scope.includesSubAgent ? null : onlyLinkedPullRequest(linkedUrls);
  return only ? { kind: "pull", url: only, list: true, overview: true } : { kind: "overview" };
}

/** What {@link showSessionPullRequests} shows: the session's target, or the overview without one. */
export function sessionPullRequestsShowTarget(
  sessionId: string | null,
  linkedUrls: readonly string[],
  scope: SessionPullRequestsScope = {},
): PullRequestsTarget {
  return sessionId ? sessionPullRequestsTarget(linkedUrls, scope) : { kind: "overview" };
}

/**
 * Show a session's pull requests from outside its tabs, such as the composer's PR chip: its one
 * PR on Overview, or all of them.
 */
export function showSessionPullRequests(
  show: (target: PullRequestsTarget, options: ShowPullRequestsOptions) => void,
  sessionId: string | null,
  linkedUrls: readonly string[],
  options: ShowPullRequestsOptions,
  scope: SessionPullRequestsScope = {},
): void {
  show(sessionPullRequestsShowTarget(sessionId, linkedUrls, scope), options);
}

/** The person showed or folded the list with its toggle in `tabId`; that tab keeps it. */
export function pullRequestListChosen(sessionId: string, tabId: string, shown: boolean): void {
  const key = tabKey(sessionId, tabId);
  useListShownTabs.setState((tabs) => {
    if (shown) return { ...tabs, [key]: true };
    const { [key]: _folded, ...rest } = tabs;
    return rest;
  }, true);
}

/** Whether `tabId` shows the list beside its pull request right now, outside a render. */
export function pullRequestListShownNow(sessionId: string, tabId: string): boolean {
  return useListShownTabs.getState()[tabKey(sessionId, tabId)] === true;
}

/** Whether `tabId` shows the list beside its pull request: folded until the person shows it. */
export function usePullRequestListShown(sessionId: string, tabId: string): boolean {
  return useListShownTabs((tabs) => tabs[tabKey(sessionId, tabId)] === true);
}

export function resetPullRequestListBesideForTests(): void {
  useListShownTabs.setState({}, true);
}
