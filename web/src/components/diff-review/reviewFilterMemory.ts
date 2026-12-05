// The file filters each review last showed in a workspace tab, kept while the app runs, so
// leaving a review (for its pull request's Overview, or back through the tab's history) and
// coming back shows the same files. Outside a tab that provides a memory scope nothing is kept.
// The owned-only choice is remembered on its own, on this device (see ownedFilesPreference.ts).

import { createContext, useContext } from "react";

import {
  DEFAULT_DIFF_REVIEW_FILTERS,
  type DiffReviewFilters,
  hasActiveFilters,
} from "./diffReviewModel";

/** How many reviews keep their filters; the least recently shown is forgotten first. */
export const MAX_REMEMBERED_REVIEW_FILTERS = 100;

/** Whose filters a review remembers, such as one workspace tab's; null keeps none. */
export const ReviewFilterMemoryScope = createContext<string | null>(null);

/** The key `reviewScope`'s filters are kept by in the surrounding memory scope; null for none. */
export function useReviewFilterMemoryKey(reviewScope: string): string | null {
  const holder = useContext(ReviewFilterMemoryScope);
  return holder === null ? null : `${holder}\u0000${reviewScope}`;
}

// Insertion order is recency: each write moves its review to the end.
const remembered = new Map<string, DiffReviewFilters>();

/** The filters kept by `key`; the defaults for a review that changed none, or no key. */
export function readReviewFilters(key: string | null): DiffReviewFilters {
  return (key !== null && remembered.get(key)) || DEFAULT_DIFF_REVIEW_FILTERS;
}

/** Keep `filters` by `key`; the defaults forget it, and no key keeps nothing. */
export function rememberReviewFilters(key: string | null, filters: DiffReviewFilters): void {
  if (key === null) return;
  remembered.delete(key);
  const chosen = { ...filters, ownedFilesOnly: false };
  if (!hasActiveFilters(chosen)) return;
  remembered.set(key, chosen);
  for (const oldest of remembered.keys()) {
    if (remembered.size <= MAX_REMEMBERED_REVIEW_FILTERS) break;
    remembered.delete(oldest);
  }
}

/** Forget every review's filters; for tests. */
export function resetRememberedReviewFilters(): void {
  remembered.clear();
}
