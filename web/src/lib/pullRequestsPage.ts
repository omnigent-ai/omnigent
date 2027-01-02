// The Pull requests page's model: which PRs a filter keeps, what each session's
// follow-up signal is, and how rows group and order. Pure, so the page only renders it.

import type { PullRequestsPageItem, PullRequestsPageSession } from "@/lib/pullRequestsPageApi";
import type {
  PullRequestsPageGrouping,
  PullRequestsPageOrder,
  PullRequestsPageStateFilter,
} from "@/lib/pullRequestsPagePreferences";
import type { PullRequestListDirection } from "@/lib/pullRequestListPreferences";
import { githubPullRequestLocation } from "@/lib/pullRequestReference";
import { sortByKey } from "@/shell/pullRequestListModel";
import { getPullRequestLifecycle, type PullRequestLifecycle } from "@/lib/pullRequestStatus";

/** A PR's lifecycle, or "unknown" until a host reports its state. */
export type PullRequestsPageLifecycle = PullRequestLifecycle | "unknown";

export function pullRequestsPageLifecycle(pr: PullRequestsPageItem): PullRequestsPageLifecycle {
  return getPullRequestLifecycle(pr) ?? "unknown";
}

/** Open, a draft, or not yet known to be anything else. */
export function isOpenOrUnknown(pr: PullRequestsPageItem): boolean {
  const lifecycle = pullRequestsPageLifecycle(pr);
  return lifecycle === "open" || lifecycle === "draft" || lifecycle === "unknown";
}

export function matchesStateFilter(
  pr: PullRequestsPageItem,
  filter: PullRequestsPageStateFilter,
): boolean {
  if (filter === "all") return true;
  if (filter === "open") return isOpenOrUnknown(pr);
  return pullRequestsPageLifecycle(pr) === filter;
}

/** Whether the session's agent stopped before finishing, so its PR waits on the viewer. */
export function isAgentStopped(session: PullRequestsPageSession): boolean {
  return (
    (session.run_interrupted_at !== null && session.status !== "running") ||
    session.status === "failed" ||
    (session.status === "running" && session.runner_online === false)
  );
}

export type SessionFollowUp =
  { kind: "stopped" } | { kind: "idle"; /** Epoch seconds. */ since: number } | null;

/** The signal a session shows beside an open PR; merged and closed PRs show none. */
export function sessionFollowUp(
  pr: PullRequestsPageItem,
  session: PullRequestsPageSession,
): SessionFollowUp {
  if (!isOpenOrUnknown(pr)) return null;
  if (isAgentStopped(session)) return { kind: "stopped" };
  if (session.status === "idle") return { kind: "idle", since: session.updated_at };
  return null;
}

/** When the PR's longest-waiting session stopped or went idle, or null while none waits. */
export function waitingSince(pr: PullRequestsPageItem): number | null {
  let earliest: number | null = null;
  for (const session of pr.sessions) {
    const followUp = sessionFollowUp(pr, session);
    if (followUp === null) continue;
    const at =
      followUp.kind === "idle"
        ? followUp.since
        : (session.run_interrupted_at ?? session.updated_at);
    if (earliest === null || at < earliest) earliest = at;
  }
  return earliest;
}

/**
 * `owner/repo` and number from the PR's own link where it parses, so the label names what
 * the link opens; otherwise the server's, for hosts whose links it doesn't know.
 */
export function pullRequestLocation(
  pr: PullRequestsPageItem,
): { repository: string; number: number } | null {
  const parsed = githubPullRequestLocation(pr.url);
  if (parsed) return { repository: parsed.repository, number: parsed.number };
  return pr.repository && pr.number !== null
    ? { repository: pr.repository, number: pr.number }
    : null;
}

/** Only an https link opens on its code host. */
export function externalPullRequestUrl(url: string): string | null {
  try {
    return new URL(url).protocol === "https:" ? url : null;
  } catch {
    return null;
  }
}

export function pullRequestHostName(url: string): string | null {
  try {
    return new URL(url).hostname || null;
  } catch {
    return null;
  }
}

/**
 * One entry per PR across the loaded pages, each with every session that links it. Pages
 * split by session, so a PR shows up on each page that has one of its sessions. Merged the
 * way the server merges within a page: the most recent state check wins, and sessions read
 * most recently updated first.
 */
export function mergePullRequestsPages(
  pages: readonly (readonly PullRequestsPageItem[])[],
): PullRequestsPageItem[] {
  const byUrl = new Map<string, PullRequestsPageItem>();
  for (const page of pages) {
    for (const entry of page) {
      const known = byUrl.get(entry.url);
      if (!known) {
        byUrl.set(entry.url, { ...entry, sessions: [...entry.sessions] });
        continue;
      }
      const ids = new Set(known.sessions.map((session) => session.id));
      known.sessions.push(...entry.sessions.filter((session) => !ids.has(session.id)));
      if (entry.last_seen_at !== null) {
        known.last_seen_at = Math.max(known.last_seen_at ?? 0, entry.last_seen_at);
      }
      if ((entry.state_checked_at ?? 0) > (known.state_checked_at ?? 0)) {
        known.state = entry.state;
        known.is_draft = entry.is_draft;
        known.state_checked_at = entry.state_checked_at;
        known.title = entry.title || known.title;
      } else if (!known.title) {
        known.title = entry.title;
      }
    }
  }
  const merged = [...byUrl.values()];
  for (const entry of merged) entry.sessions.sort(byRecentUpdate);
  return merged;
}

function byRecentUpdate(left: PullRequestsPageSession, right: PullRequestsPageSession): number {
  if (left.updated_at !== right.updated_at) return right.updated_at - left.updated_at;
  return left.id < right.id ? -1 : left.id > right.id ? 1 : 0;
}

export interface SessionChoice {
  id: string;
  title: string | null;
}

/** Every session the list names, most recently updated first. */
export function listedSessions(prs: readonly PullRequestsPageItem[]): SessionChoice[] {
  const byId = new Map<string, PullRequestsPageSession>();
  for (const pr of prs) {
    for (const session of pr.sessions) {
      const known = byId.get(session.id);
      if (!known || known.updated_at < session.updated_at) byId.set(session.id, session);
    }
  }
  return [...byId.values()]
    .sort((left, right) => right.updated_at - left.updated_at)
    .map(({ id, title }) => ({ id, title }));
}

function updatedAt(pr: PullRequestsPageItem): number {
  return pr.last_seen_at ?? Math.max(0, ...pr.sessions.map((session) => session.updated_at));
}

function sortKey(
  order: PullRequestsPageOrder,
  pr: PullRequestsPageItem,
): string | number | undefined {
  switch (order) {
    case "waiting":
      // Ascending puts the shortest wait first, i.e. the latest "since". A PR with no
      // waiting session sorts as zero wait.
      return -(waitingSince(pr) ?? Number.POSITIVE_INFINITY);
    case "updated":
      return updatedAt(pr);
    case "number":
      return pullRequestLocation(pr)?.number;
    case "title":
      return pr.title ?? undefined;
    case "repository":
      return pullRequestLocation(pr)?.repository;
  }
}

export function sortPullRequestsPageItems(
  prs: readonly PullRequestsPageItem[],
  order: PullRequestsPageOrder,
  direction: PullRequestListDirection,
): PullRequestsPageItem[] {
  return sortByKey(
    prs,
    (pr) => sortKey(order, pr),
    direction,
    (pr) => pullRequestLocation(pr)?.number ?? 0,
  );
}

export interface PullRequestsPageGroup {
  key: string;
  /** Null for the single ungrouped list. */
  label: string | null;
  pullRequests: PullRequestsPageItem[];
}

const FOLLOW_UP_GROUPS = [
  { key: "stopped", label: "Agent stopped" },
  { key: "open", label: "Other open" },
  { key: "merged", label: "Merged" },
  { key: "closed", label: "Closed" },
] as const;

function followUpGroupKey(pr: PullRequestsPageItem): (typeof FOLLOW_UP_GROUPS)[number]["key"] {
  if (isOpenOrUnknown(pr)) {
    return pr.sessions.some(isAgentStopped) ? "stopped" : "open";
  }
  return pullRequestsPageLifecycle(pr) === "merged" ? "merged" : "closed";
}

/**
 * Groups in display order, each keeping `sorted`'s order; empty groups are left out.
 *
 * @param onlySessionId The session filter, if set: session grouping then heads only that
 *   session, since rows show only its link.
 */
export function groupPullRequestsPageItems(
  sorted: readonly PullRequestsPageItem[],
  grouping: PullRequestsPageGrouping,
  untitledSession: string,
  onlySessionId?: string,
): PullRequestsPageGroup[] {
  if (grouping === "none") {
    return sorted.length > 0 ? [{ key: "all", label: null, pullRequests: [...sorted] }] : [];
  }
  if (grouping === "follow_up") {
    return FOLLOW_UP_GROUPS.map(({ key, label }) => ({
      key,
      label,
      pullRequests: sorted.filter((pr) => followUpGroupKey(pr) === key),
    })).filter((group) => group.pullRequests.length > 0);
  }
  if (grouping === "repository") {
    const groups = new Map<string, PullRequestsPageGroup>();
    for (const pr of sorted) {
      const label = pullRequestLocation(pr)?.repository ?? pullRequestHostName(pr.url) ?? "Other";
      const group = groups.get(label) ?? { key: `repository:${label}`, label, pullRequests: [] };
      group.pullRequests.push(pr);
      groups.set(label, group);
    }
    return [...groups.values()].sort((left, right) =>
      (left.label ?? "").localeCompare(right.label ?? ""),
    );
  }
  // A PR linked from several sessions is listed under each of them.
  const sessions = listedSessions(sorted).filter(
    ({ id }) => onlySessionId === undefined || id === onlySessionId,
  );
  return sessions
    .map(({ id, title }) => ({
      key: `session:${id}`,
      label: title || untitledSession,
      pullRequests: sorted.filter((pr) => pr.sessions.some((session) => session.id === id)),
    }))
    .filter((group) => group.pullRequests.length > 0);
}
