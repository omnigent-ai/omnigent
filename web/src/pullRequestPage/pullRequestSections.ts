// The pull request page's sections, in the order its tabs, picker and measurements list them.

import type {
  PullRequest,
  PullRequestChangedFilesResult,
} from "@/newPullRequestPage/hooks/usePullRequests";
import type { PullRequestSubtab } from "@/shell/pullRequestPanelView";

import type { PullRequestDetailsState } from "./detailsLayout";

export interface PullRequestPageSection {
  id: PullRequestSubtab;
  label: string;
  /** The tab's count; absent while unknown. */
  count?: number;
  /** More exist beyond `count`. */
  partial?: boolean;
}

/** Overview, Commits where the PR shows them, and Changes; Commits and Changes count once known. */
export function pullRequestPageSections(
  state: Pick<PullRequestDetailsState, "tabs">,
): PullRequestPageSection[] {
  const { tabs } = state;
  return [
    { id: "summary", label: "Overview" },
    ...(tabs.commits.shown
      ? [{ id: "commits" as const, label: "Commits", count: tabs.commits.count }]
      : []),
    { id: "changes", label: "Changes", ...tabs.changes },
  ];
}

/**
 * The Changes tab's count from the changed-files read: GitHub's total where it gives one, else
 * the files listed, a lower bound when the list was cut short. Unknown until the read answers.
 */
export function changedFilesTabCount(
  data:
    | Pick<PullRequestChangedFilesResult, "available" | "data" | "has_more" | "total_count">
    | undefined,
): { count?: number; partial?: boolean } {
  if (!data || data.available === false) return {};
  if (typeof data.total_count === "number") return { count: data.total_count };
  return { count: data.data.length, ...(data.has_more ? { partial: true } : {}) };
}

/** GitHub's own count for the PR when it reports one: a non-negative integer. */
function reportedCount(value: number | null | undefined): number | undefined {
  return typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : undefined;
}

/**
 * The Changes tab's count: GitHub's file total from the PR's first read, so it shows with the
 * title, else the changed-files read's count once that answers.
 */
export function changesTabCount(
  pr: Pick<PullRequest, "changed_files">,
  data: Parameters<typeof changedFilesTabCount>[0],
): { count?: number; partial?: boolean } {
  const reported = reportedCount(pr.changed_files);
  return reported === undefined ? changedFilesTabCount(data) : { count: reported };
}

/**
 * The lines added and removed the header shows: GitHub's totals from the PR's first read,
 * else `fromFiles`, the changed files' own sums once they load.
 */
export function pullRequestLineTotals(
  pr: Pick<PullRequest, "additions" | "deletions">,
  fromFiles: () => { added: number; removed: number } | undefined,
): { added: number; removed: number } | undefined {
  const added = reportedCount(pr.additions);
  const removed = reportedCount(pr.deletions);
  return added === undefined || removed === undefined ? fromFiles() : { added, removed };
}
