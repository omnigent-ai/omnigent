// A Pull Requests list row from the pull request metadata catalog: the entry's fields through the
// same row model as a host read, so a row reads alike whichever source filled it.

import type { PullRequestListStats } from "@/lib/pullRequestListStats";
import type { CatalogEntry, CatalogField } from "@/lib/pullRequestMetadata/types";
import { knownMergeReadinessStatus, type MergeReadinessView } from "@/lib/mergeReadiness";
import type {
  PullRequestAssociation,
  PullRequestReviewer,
} from "@/newPullRequestPage/hooks/usePullRequests";

import {
  needsViewer,
  pullRequestListRow,
  pullRequestReviewStatus,
  type PullRequestListRow,
} from "./pullRequestListModel";

/** What a list row shows, as the catalog asks for it. */
export const LIST_ROW_FIELDS: readonly CatalogField[] = [
  "title",
  "state",
  "author",
  "reviewers",
  "reviews",
  "labels",
  "ci",
  "size",
  "updatedAt",
  "refs",
];

/** When the newest part of the entry was read, on the host's clock. */
function newestReadAt(entry: CatalogEntry): number {
  return Math.max(0, ...Object.values(entry.setAt).map((stamp) => stamp.readAt));
}

/** The entry's diff size, update time, state and CI, as the row's stats source. */
export function catalogListStats(entry: CatalogEntry): PullRequestListStats {
  const { data } = entry;
  return {
    additions: data.additions,
    deletions: data.deletions,
    changedFiles: data.changedFiles,
    updatedAt: data.updatedAt,
    headSha: data.headSha,
    ...(data.baseSha ? { baseSha: data.baseSha } : {}),
    dispatchedAt: newestReadAt(entry),
    extended: true,
    ...(data.state ? { state: data.state } : {}),
    ...(data.isDraft === undefined ? {} : { isDraft: data.isDraft }),
    ...(data.ci ? { ci: data.ci.rollup, ciHeadSha: data.ci.headSha } : {}),
  };
}

/** Requested reviewers wait on a review; each reviewer's latest review says where they stand. */
function catalogReviewers(entry: CatalogEntry): PullRequestReviewer[] {
  const byLogin = new Map<string, PullRequestReviewer>();
  for (const reviewer of entry.data.requestedReviewers ?? [])
    byLogin.set(reviewer.login.toLowerCase(), { ...reviewer, state: "PENDING" });
  for (const review of entry.data.reviews ?? []) {
    // A request made after a review asks again, so it stays pending.
    if (byLogin.has(review.login.toLowerCase())) continue;
    byLogin.set(review.login.toLowerCase(), {
      login: review.login,
      kind: "user",
      state: review.state,
    });
  }
  return [...byLogin.values()];
}

/** GitHub's review decision, or undefined where the entry holds none it can trust. */
function catalogReviewDecision(entry: CatalogEntry): string | null | undefined {
  const read = entry.reviewDecision;
  // Trusted only for its head: a push can dismiss reviews, and revalidation reads no decision.
  return read && read.headSha === entry.data.headSha ? read.decision : undefined;
}

/**
 * The row the catalog's entry makes for `association`: its state, draft, CI and size through
 * the row model as a stats read's, and its title, author, labels and reviewers from the entry.
 * Without `viewerKnown`, what depends on the account that read it (Needs you) stays blank.
 */
export function catalogListRow(
  association: PullRequestAssociation,
  entry: CatalogEntry,
  readiness?: MergeReadinessView,
  { viewerKnown = true }: { viewerKnown?: boolean } = {},
): PullRequestListRow {
  const viewer = viewerKnown ? entry.key.reader.login : null;
  const row = pullRequestListRow(
    association,
    undefined,
    viewer,
    catalogListStats(entry),
    readiness,
  );
  const reviewers = catalogReviewers(entry);
  const reviewDecision = catalogReviewDecision(entry);
  const { data } = entry;
  const author = data.author ?? null;
  const failing = data.ci?.rollup === "failing" ? 1 : 0;
  return {
    ...row,
    title: data.title?.trim() || row.title,
    author,
    labels: data.labels?.map((label) => label.name) ?? row.labels,
    reviewers,
    review: pullRequestReviewStatus(reviewers, reviewDecision),
    needsYou:
      viewer !== null &&
      data.state !== undefined &&
      needsViewer(
        {
          state: data.state,
          is_draft: data.isDraft === true,
          author,
          reviewers,
          review_decision: reviewDecision,
          // The catalog keeps the rollup, not counts: a failing head counts as one failing check.
          checks: { passing: 0, failing, pending: 0, total: failing, runs: [], partial: true },
        },
        viewer,
        row.mergeReadinessView ? knownMergeReadinessStatus(row.mergeReadinessView) : undefined,
      ),
  };
}
