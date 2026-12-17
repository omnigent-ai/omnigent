// The people and teams this workspace user requested reviews from recently in an organization,
// kept on this device so reviewer pickers rank them first, and those they removed from Recent.
// Logins only; names come from the pickers' other sources.

import { z } from "zod";

import { pullRequestLinkParts } from "@/lib/codeHosts";
import { createDeviceRecentList } from "@/lib/deviceRecentList";
import type { Person } from "@/lib/peopleSearch";

/** How many people an organization remembers, most recent first. */
export const MAX_REQUESTED_REVIEWERS = 20;

type RequestedReviewer = Pick<Person, "login" | "kind">;

/** How many people an organization keeps out of Recent, most recently removed first. */
export const MAX_REMOVED_RECENT_REVIEWERS = 100;

const reviewerItem = z.object({ login: z.string().min(1), kind: z.enum(["user", "team"]) });
const sameReviewer = (left: RequestedReviewer, right: RequestedReviewer) =>
  left.kind === right.kind && left.login.toLowerCase() === right.login.toLowerCase();

const list = createDeviceRecentList<RequestedReviewer>({
  storagePrefix: "omnigent:requested-reviewers",
  field: "reviewers",
  maxItems: MAX_REQUESTED_REVIEWERS,
  maxScopes: 50,
  item: reviewerItem,
  same: sameReviewer,
});

// Who the user removed from Recent: not offered there again, even when seen on other PRs,
// until they request a review from them.
const removed = createDeviceRecentList<RequestedReviewer>({
  storagePrefix: "omnigent:removed-recent-reviewers",
  field: "reviewers",
  maxItems: MAX_REMOVED_RECENT_REVIEWERS,
  maxScopes: 50,
  item: reviewerItem,
  same: sameReviewer,
});

/** A pull request's organization on its host, any host, or null for a link that names none. */
function scopeOf(prUrl: string): string[] | null {
  const target = pullRequestLinkParts(prUrl);
  return target ? [target.host, target.repository.split("/")[0]] : null;
}

/** Who requested reviewers are kept for now; take it when a change is made. */
export const requestedReviewersOwner = list.owner;

/** Remember reviews just requested on `prUrl` for `owner`, the latest first. */
export function recordRequestedReviewers(
  prUrl: string,
  requested: readonly RequestedReviewer[],
  owner: string | null,
): void {
  const scope = scopeOf(prUrl);
  if (!scope) return;
  const added = requested.map(({ login, kind }) => ({ login, kind }));
  list.record(scope, added, owner);
  // Asking for a review again brings someone removed from Recent back.
  if (added.length === 0 || owner === null || owner !== list.owner()) return;
  const kept = removed.read(scope);
  const left = kept.filter((known) => !added.some((fresh) => sameReviewer(fresh, known)));
  if (left.length !== kept.length) removed.write(scope, left);
}

/**
 * Take `target` out of Recent in `prUrl`'s organization for the current user: forget the
 * request, and keep them from being offered there again. Requests and withdraws nothing.
 */
export function removeRecentReviewer(prUrl: string, target: RequestedReviewer): void {
  const scope = scopeOf(prUrl);
  const owner = removed.owner();
  if (!scope || owner === null) return;
  const { login, kind } = target;
  const requested = list.read(scope);
  const left = requested.filter((known) => !sameReviewer(known, target));
  if (left.length !== requested.length) list.write(scope, left);
  removed.record(scope, [{ login, kind }], owner);
}

/** Whether `target` was removed from Recent, from what {@link useRemovedRecentReviewers} gave. */
export function isRemovedRecentReviewer(
  removedReviewers: readonly RequestedReviewer[],
  target: RequestedReviewer,
): boolean {
  return removedReviewers.some((known) => sameReviewer(known, target));
}

/** Who the user removed from Recent in `prUrl`'s organization, most recently removed first. */
export function useRemovedRecentReviewers(prUrl: string | null): readonly RequestedReviewer[] {
  return removed.useItems(prUrl ? scopeOf(prUrl) : null);
}

const NO_PEOPLE: Person[] = [];

/** Who this user requested recently in `prUrl`'s organization, most recent first. */
export function useRequestedReviewers(prUrl: string | null): Person[] {
  const reviewers = list.useItems(prUrl ? scopeOf(prUrl) : null);
  return peopleOf(reviewers);
}

// One array per stored list, so a picker folds its people again only when it changed.
const peopleFor = new WeakMap<readonly RequestedReviewer[], Person[]>();
function peopleOf(reviewers: readonly RequestedReviewer[]): Person[] {
  if (reviewers.length === 0) return NO_PEOPLE;
  let people = peopleFor.get(reviewers);
  if (!people) {
    people = reviewers.map(({ login, kind }) => ({ login, kind, name: null }));
    peopleFor.set(reviewers, people);
  }
  return people;
}

/** Forget subscriptions, so a test starts clean. */
export function resetRequestedReviewersForTests(): void {
  list.resetForTests();
  removed.resetForTests();
}
