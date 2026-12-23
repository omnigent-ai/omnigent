// Matches loaded sessions against ⌘K's query with the QuickPick matcher, so a session shows
// as the user types, before the server's search answers. PR numbers match linked sessions.

import {
  type CandidateMatch,
  compareCandidateMatches,
  type MatchRange,
  type MatchStrategy,
  matchCandidate,
  occurrenceRanges,
  type PreparedField,
  prepareFields,
  type SearchField,
  tokenizeQuery,
} from "@/components/ui/quick-pick";
import type { Conversation } from "@/hooks/useConversations";
import { gitProviderCopy } from "@/lib/gitProviders";
import {
  parsePullRequestReference,
  type PullRequestReferenceContext,
  pullRequestKey,
} from "@/lib/pullRequestReference";

import { conversationDisplayLabel } from "./sidebarNav";

export interface SessionMatch {
  session: Conversation;
  /** Highlight ranges in the session's display label. */
  labelRanges: readonly MatchRange[];
  /** Which linked PR matched, even when the session title doesn't mention it. */
  pullRequestLabel?: string;
}

const LABEL_WEIGHT = 30;
const ALIAS_WEIGHT = 10;
const NO_RANGES: readonly MatchRange[] = [];

// Hidden terms: a branch, agent, session ID or linked pull request finds the session.
// Identifiers match only as written, so their scattered characters don't match other queries.
function sessionAliases(session: Conversation): SearchField[] {
  const pullRequest = session.pull_request;
  const alias = (text: string, matching: MatchStrategy = "fuzzy"): SearchField => ({
    text,
    weight: ALIAS_WEIGHT,
    matching,
  });
  return [
    alias(session.id, "contiguous"),
    alias(session.git_branch ?? ""),
    alias(session.agent_name ?? ""),
    ...(pullRequest
      ? [
          alias(`${pullRequest.repository}#${pullRequest.number}`, "contiguous"),
          alias(pullRequest.title ?? ""),
        ]
      : []),
  ];
}

interface PreparedSession {
  label: string;
  fields: PreparedField[];
}

// Rows are replaced on every change, so a cache keyed by row stays current; the label is
// compared too, because an optimistic title can change it.
const preparedSessions = new WeakMap<Conversation, PreparedSession>();

function prepareSession(session: Conversation): PreparedSession {
  const label = conversationDisplayLabel(session);
  const cached = preparedSessions.get(session);
  if (cached?.label === label) return cached;
  const prepared = {
    label,
    fields: prepareFields([
      { key: "label", text: label, weight: LABEL_WEIGHT },
      ...sessionAliases(session),
    ]),
  };
  preparedSessions.set(session, prepared);
  return prepared;
}

const PULL_REQUEST_NUMBER = /^(?:[#!]|(?:pr|pull\s+request)\s*[#-]?)(\d+)$/i;
// The pull request pages of the providers sessions link to, other than GitHub's.
const OTHER_PULL_REQUEST_PATH = /\/(?:merge_requests|pullrequest|pull-requests)\/\d+(?:\/|$)/;
// What a GitHub link parses with: nothing known about the session, as none is open here.
const NO_SESSION_CONTEXT: PullRequestReferenceContext = {
  numberPrefix: "#",
  sessionPullRequests: [],
  accountHosts: [],
};

/** Whether `link` names a pull request, rather than any other page, however it's cased. */
function isPullRequestLink(link: string): boolean {
  if (!/^https?:\/\//i.test(link)) return false;
  // Read as the lookup compares it, so the two agree on any casing.
  const key = pullRequestKey(link);
  const parsed = parsePullRequestReference(key, NO_SESSION_CONTEXT);
  if (parsed?.kind === "link" && parsed.number !== null) return true;
  try {
    return OTHER_PULL_REQUEST_PATH.test(new URL(key).pathname);
  } catch {
    return false;
  }
}

/** A bare number can also be a ticket, year or other text in a session. */
export function isBareNumber(query: string): boolean {
  return /^\d+$/.test(query.trim());
}

/** Only explicit PR references restrict the results to linked sessions. */
export function isPullRequestLookup(query: string): boolean {
  const trimmed = query.trim();
  return PULL_REQUEST_NUMBER.test(trimmed) || isPullRequestLink(trimmed);
}

/** A link can name a sub-page of the PR, such as its files. */
function matchesPullRequestLink(pasted: string, url: string): boolean {
  const linked = pullRequestKey(url);
  return pasted === linked || pasted.startsWith(`${linked}/`);
}

function matchPullRequests(sessions: readonly Conversation[], query: string): SessionMatch[] {
  const bare = isBareNumber(query);
  const digits = bare ? query : PULL_REQUEST_NUMBER.exec(query)?.[1];
  const number = digits ? Number(digits) : null;
  const pasted = number === null ? pullRequestKey(query) : null;
  const linked: SessionMatch[] = [];
  const titles: SessionMatch[] = [];
  for (const session of sessions) {
    const pr = session.pull_request;
    if (pr && (pasted ? matchesPullRequestLink(pasted, pr.url) : pr.number === number)) {
      const prefix = gitProviderCopy(pr.provider, undefined, pr.provider_display).prNumberPrefix;
      linked.push({
        session,
        labelRanges: NO_RANGES,
        pullRequestLabel: `${pr.repository}${prefix}${pr.number}`,
      });
    } else if (number !== null && session.additional_pull_request_numbers?.includes(number)) {
      // The other PRs can be in different repositories from the primary one.
      linked.push({ session, labelRanges: NO_RANGES, pullRequestLabel: `PR #${number}` });
    } else if (bare) {
      const labelRanges = occurrenceRanges(query, conversationDisplayLabel(session));
      if (labelRanges.length) titles.push({ session, labelRanges });
    }
  }
  const newestFirst = (a: SessionMatch, b: SessionMatch) => byRecentActivity(a.session, b.session);
  return [...linked.sort(newestFirst), ...titles.sort(newestFirst)];
}

/**
 * Sessions matching `query`, best match first; equally good matches put the most recently
 * active first. A bare number also matches session titles, after exact PR matches.
 */
export function matchSessions(sessions: readonly Conversation[], query: string): SessionMatch[] {
  const trimmed = query.trim();
  if (isBareNumber(trimmed) || isPullRequestLookup(trimmed)) {
    return matchPullRequests(sessions, trimmed);
  }
  const tokens = tokenizeQuery(trimmed);
  if (tokens.length === 0) return [];
  const matched: { session: Conversation; match: CandidateMatch }[] = [];
  for (const session of sessions) {
    const match = matchCandidate(tokens, prepareSession(session).fields);
    if (match) matched.push({ session, match });
  }
  matched.sort(
    (first, second) =>
      compareCandidateMatches(first.match, second.match) ||
      byRecentActivity(first.session, second.session),
  );
  return matched.map(({ session, match }) => ({
    session,
    labelRanges: match.ranges.label ?? NO_RANGES,
  }));
}

function byRecentActivity(first: Conversation, second: Conversation): number {
  return (second.updated_at ?? 0) - (first.updated_at ?? 0) || first.id.localeCompare(second.id);
}
