// What a session's chat looked up for its PR references, for as long as the session is open. A
// chat keeps growing and its rows come and go as it scrolls, so each PR goes out once, a failure
// once more, and what came back stands in for any later read of it.

import type { QueryClient } from "@tanstack/react-query";

import { parseCodeHostPullRequestUrl } from "@/lib/codeHosts";
import { pullRequestKey } from "@/lib/pullRequestReference";

import { MAX_LOOKUPS_PER_PAGE, type PageLookupBudget } from "./lookupQueue";
import { sessionPullRequestTarget } from "./reference";
import {
  FOUND_FRESH_MS,
  keepsCachedReference,
  type ReferenceLookup,
  referenceQueryKey,
} from "./useReferencedPullRequest";

/** How long a failed lookup waits before its one retry. */
export const FAILED_RETRY_MS = 30_000;
/** Lookups one reference sends in a view, as one account: its first, and a failure's retry. */
export const MAX_ATTEMPTS_PER_REFERENCE = 2;

/** A view's answers, by reference key, so a later read of one is never sent. */
export interface ReferenceLookupRecord {
  /** The answer the view has for `key`, shown while it isn't looked up. */
  remembered: (key: string) => ReferenceLookup | undefined;
  /** The answer that stands in for `key`'s lookup at `now`; undefined when it may go out. */
  insteadOfLookup: (key: string, now: number) => ReferenceLookup | undefined;
  /** Notes that `key`'s lookup went out. */
  sent: (key: string) => void;
  /**
   * Keeps an answer for `key`, a lookup's or one the shared cache settled on, unless the record
   * has a newer one: the newer read wins, and a failure never replaces what a read did say.
   */
  answered: (key: string, answer: ReferenceLookup) => void;
  /** Whether the view has read, or been told of, `key`'s PR. */
  tracks: (key: string) => boolean;
  /** Notes that the view shows `key`'s PR, however its answer came, so later ones reach it. */
  watch: (key: string) => void;
}

export interface SessionReferenceLookups {
  budget: PageLookupBudget;
  record: ReferenceLookupRecord;
}

/**
 * A new session view's record, with one cap over the PRs it looks up, by URL: one that's read
 * again as another account takes no more of it, but has its own key, and so its own answers.
 */
export function createSessionReferenceLookups(cap = MAX_LOOKUPS_PER_PAGE): SessionReferenceLookups {
  const urls = new Set<string>();
  const entries = new Map<string, { attempts: number; answer?: ReferenceLookup }>();
  return {
    budget: {
      admit(_key, url) {
        // One PR takes one place however its links spell it.
        const pullRequest = pullRequestKey(url);
        if (urls.has(pullRequest)) return true;
        if (urls.size >= cap) return false;
        urls.add(pullRequest);
        return true;
      },
    },
    record: {
      remembered: (key) => entries.get(key)?.answer,
      insteadOfLookup(key, now) {
        const entry = entries.get(key);
        if (!entry) return undefined;
        // What a read said stands in, whoever read it.
        if (entry.answer && entry.answer.kind !== "failed") return entry.answer;
        if (entry.attempts === 0) return undefined;
        const answer = entry.answer ?? { kind: "failed", readAt: 0 };
        if (entry.attempts >= MAX_ATTEMPTS_PER_REFERENCE) return answer;
        return now - answer.readAt >= FAILED_RETRY_MS ? undefined : answer;
      },
      sent(key) {
        const entry = entries.get(key);
        if (entry) entry.attempts += 1;
        else entries.set(key, { attempts: 1 });
      },
      tracks: (key) => entries.has(key),
      watch(key) {
        if (!entries.has(key)) entries.set(key, { attempts: 0 });
      },
      answered(key, answer) {
        const entry = entries.get(key) ?? { attempts: 0 };
        if (keepsCachedReference(entry.answer, answer)) return;
        entry.answer = answer;
        entries.set(key, entry);
      },
    },
  };
}

/**
 * Keeps `record` told of every answer the shared cache settles on for a PR the view has read,
 * whoever wrote it, so one that arrives while the view's row for it is scrolled away isn't lost
 * once the cache lets the query go. Returns the stop.
 */
export function followSharedReferenceAnswers(
  queryClient: QueryClient,
  record: ReferenceLookupRecord,
): () => void {
  return queryClient.getQueryCache().subscribe((event) => {
    if (event.type !== "updated" || event.action.type !== "success") return;
    const key = JSON.stringify(event.query.queryKey);
    const answer = event.query.state.data as ReferenceLookup | undefined;
    if (answer && record.tracks(key)) record.answered(key, answer);
  });
}

/** A PR linked to a session, as the session's stored list or overview names it. */
export interface KnownLinkedPullRequest {
  url: string;
  number: number;
  host?: string | null;
  provider?: string | null;
  title?: string | null;
}

/** What a session's PR data already in the app says of its PRs, with no read of its own. */
export interface KnownSessionPullRequests {
  linked: readonly KnownLinkedPullRequest[];
  /** The session's selected PR, as its overview read it; null while none has been read. */
  selected: {
    url: string;
    number: number;
    title: string;
    state: string;
    is_draft: boolean;
    head_ref?: string | null;
  } | null;
  /** Epoch ms that overview's read went out, so a late, older answer stays older; 0 if unknown. */
  selectedReadAt: number;
}

export const NO_KNOWN_SESSION_PULL_REQUESTS: KnownSessionPullRequests = {
  linked: [],
  selected: null,
  selectedReadAt: 0,
};

/**
 * The PRs a session already knows, as found answers for its chat's references: its selected PR,
 * as of when the read that described it went out, while that read is still fresh at `now`. Only
 * the browser's own reads count, since their send times compare with its lookups'. A stored PR's
 * check time is on the server's clock, so its link looks it up instead.
 */
export function sessionPullRequestSeeds(
  known: KnownSessionPullRequests,
  now: number,
): SessionPullRequestSeed[] {
  const { selected, selectedReadAt } = known;
  if (!selected || selectedReadAt <= 0 || now - selectedReadAt > FOUND_FRESH_MS) return [];
  const target =
    sessionPullRequestTarget(selected.url, known.linked) ??
    parseCodeHostPullRequestUrl(selected.url);
  if (!target) return [];
  const { number, title, state, is_draft } = selected;
  const pr = { number, title, state, is_draft, updated_at: null };
  return [
    {
      url: target.url,
      found: {
        kind: "found",
        pr: { ...pr, url: target.url, repository: target.repository },
        readAt: selectedReadAt,
      },
    },
  ];
}

/** One PR a session already knows, under the URL its chat's references read it by. */
export interface SessionPullRequestSeed {
  url: string;
  found: Extract<ReferenceLookup, { kind: "found" }>;
}

/**
 * Puts what the session knows of its PRs where its chat's references look: in `record`, so a card
 * for one sends no lookup, and in the shared cache. The newest of the seed, the record's answer
 * and the cached one wins, and both get it, so one the cache let go can't come back older.
 */
export function seedSessionReferences(
  queryClient: QueryClient,
  record: ReferenceLookupRecord,
  hostSession: string,
  seeds: readonly SessionPullRequestSeed[],
): void {
  for (const { url, found } of seeds) {
    const key = referenceQueryKey(url, hostSession);
    const recordKey = JSON.stringify(key);
    const cached = queryClient.getQueryData<ReferenceLookup>(key);
    record.answered(recordKey, found);
    if (cached) record.answered(recordKey, cached);
    const newest = record.remembered(recordKey) ?? found;
    if (newest === cached) continue;
    queryClient.setQueryData(key, newest, { updatedAt: newest.readAt });
  }
}
