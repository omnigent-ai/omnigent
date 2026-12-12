// The Inbox Pull requests tab's model: merging pages, state filters, follow-up signals,
// sorting and grouping.
import { describe, expect, it } from "vitest";

import type { InboxPullRequest, InboxPullRequestSession } from "./inboxPullRequestsApi";
import {
  groupInboxPullRequests,
  isAgentStopped,
  matchesStateFilter,
  mergeInboxPullRequestPages,
  pullRequestLocation,
  sessionFollowUp,
  sortInboxPullRequests,
} from "./inboxPullRequests";

function inboxSession(overrides: Partial<InboxPullRequestSession> = {}) {
  return {
    id: "conv_a",
    title: "Widget work",
    status: "idle",
    updated_at: 1_800_000_000,
    archived: false,
    run_interrupted_at: null,
    relationship: "created",
    runner_online: true,
    host_online: true,
    ...overrides,
  } satisfies InboxPullRequestSession;
}

function pr(overrides: Partial<InboxPullRequest> = {}): InboxPullRequest {
  return {
    url: "https://git.example.com/acme/widgets/pull/12",
    provider: "github",
    host: "git.example.com",
    repository: "acme/widgets",
    number: 12,
    title: "Fix the widget",
    state: "OPEN",
    is_draft: false,
    state_checked_at: 1_800_000_000,
    last_seen_at: 1_800_000_000,
    sessions: [inboxSession()],
    ...overrides,
  };
}

const urls = (prs: readonly InboxPullRequest[]) => prs.map((item) => item.url);

describe("mergeInboxPullRequestPages", () => {
  it("joins a PR's sessions across pages once each, keeping the most recent state check", () => {
    // Catches a PR on two pages listed twice, a session doubled, or an older page's
    // stale state winning over a newer check.
    const older = pr({
      title: null,
      state: "OPEN",
      state_checked_at: 100,
      last_seen_at: 500,
      sessions: [inboxSession({ id: "conv_a" })],
    });
    const newer = pr({
      title: "Fix the widget, v2",
      state: "MERGED",
      state_checked_at: 200,
      last_seen_at: 300,
      sessions: [inboxSession({ id: "conv_a" }), inboxSession({ id: "conv_b" })],
    });
    const other = pr({ url: "https://git.example.com/acme/widgets/pull/13" });
    const merged = mergeInboxPullRequestPages([[older, other], [newer]]);
    expect(urls(merged)).toEqual([older.url, other.url]);
    expect(merged[0]!.sessions.map((session) => session.id)).toEqual(["conv_a", "conv_b"]);
    expect(merged[0]).toMatchObject({
      state: "MERGED",
      state_checked_at: 200,
      last_seen_at: 500,
      title: "Fix the widget, v2",
    });
    expect(older.sessions).toHaveLength(1);
  });

  it("orders a PR's sessions across pages newest updated first, then by id", () => {
    // Catches a later page's sessions appended after an earlier page's, whatever their age.
    const first = pr({
      sessions: [
        inboxSession({ id: "conv_d", updated_at: 100 }),
        inboxSession({ id: "conv_c", updated_at: 100 }),
      ],
    });
    const second = pr({
      sessions: [
        inboxSession({ id: "conv_b", updated_at: 300 }),
        inboxSession({ id: "conv_a", updated_at: 200 }),
      ],
    });
    const [merged] = mergeInboxPullRequestPages([[first], [second]]);
    expect(merged!.sessions.map((session) => session.id)).toEqual([
      "conv_b",
      "conv_a",
      "conv_c",
      "conv_d",
    ]);
  });
});

describe("matchesStateFilter", () => {
  it("lists drafts and unknown states under Open, and everything under All", () => {
    // Catches drafts or never-checked PRs vanishing from the default view.
    const draft = pr({ is_draft: true });
    const unknown = pr({ state: null });
    const merged = pr({ state: "MERGED" });
    const closed = pr({ state: "CLOSED" });
    expect(
      [pr(), draft, unknown, merged, closed].map((p) => matchesStateFilter(p, "open")),
    ).toEqual([true, true, true, false, false]);
    expect([draft, unknown, merged, closed].map((p) => matchesStateFilter(p, "merged"))).toEqual([
      false,
      false,
      true,
      false,
    ]);
    expect([unknown, closed].map((p) => matchesStateFilter(p, "closed"))).toEqual([false, true]);
    expect([unknown, merged, closed].every((p) => matchesStateFilter(p, "all"))).toBe(true);
  });
});

describe("follow-up signals", () => {
  it("calls an agent stopped exactly when the contract says", () => {
    // Catches an idle session (the normal "waiting on review" state) reading as stopped.
    expect(isAgentStopped(inboxSession({ status: "idle" }))).toBe(false);
    expect(isAgentStopped(inboxSession({ status: "idle", run_interrupted_at: 1 }))).toBe(true);
    expect(isAgentStopped(inboxSession({ status: "waiting", run_interrupted_at: 1 }))).toBe(true);
    expect(isAgentStopped(inboxSession({ status: "running", run_interrupted_at: 1 }))).toBe(false);
    expect(isAgentStopped(inboxSession({ status: "failed" }))).toBe(true);
    expect(isAgentStopped(inboxSession({ status: "running", runner_online: false }))).toBe(true);
    expect(isAgentStopped(inboxSession({ status: "running", runner_online: null }))).toBe(false);
    expect(isAgentStopped(inboxSession({ status: "waiting" }))).toBe(false);
  });

  it("shows Idle for an idle session beside an open PR, and nothing for a merged one", () => {
    const idle = inboxSession({ status: "idle", updated_at: 1_700_000_000 });
    expect(sessionFollowUp(pr(), idle)).toEqual({ kind: "idle", since: 1_700_000_000 });
    expect(sessionFollowUp(pr(), inboxSession({ status: "running" }))).toBeNull();
    expect(sessionFollowUp(pr({ state: "MERGED" }), idle)).toBeNull();
    expect(sessionFollowUp(pr({ state: "CLOSED" }), inboxSession({ status: "failed" }))).toBeNull();
    expect(sessionFollowUp(pr(), inboxSession({ status: "failed" }))).toEqual({ kind: "stopped" });
  });
});

describe("pullRequestLocation", () => {
  it("reads owner/repo#number from the link, not the reported fields", () => {
    // Catches a label that names a different PR than the link opens.
    expect(pullRequestLocation(pr({ repository: "other/repo", number: 99 }))).toEqual({
      repository: "acme/widgets",
      number: 12,
    });
  });

  it("uses the reported fields for a link it can't parse", () => {
    // Catches another provider's PRs sorting as number 0 and grouping under the host.
    const gitlab = pr({
      url: "https://gitlab.example.com/acme/widgets/-/merge_requests/7",
      repository: "acme/widgets",
      number: 7,
    });
    expect(pullRequestLocation(gitlab)).toEqual({ repository: "acme/widgets", number: 7 });
    expect(pullRequestLocation({ ...gitlab, number: null })).toBeNull();
  });
});

describe("sortInboxPullRequests", () => {
  const longWait = pr({
    url: "https://git.example.com/acme/widgets/pull/1",
    title: "B",
    sessions: [inboxSession({ updated_at: 1_000 })],
  });
  const shortWait = pr({
    url: "https://git.example.com/acme/widgets/pull/3",
    title: "A",
    sessions: [inboxSession({ updated_at: 5_000 })],
  });
  const running = pr({
    url: "https://git.example.com/acme/widgets/pull/2",
    title: "C",
    sessions: [inboxSession({ status: "running", updated_at: 100 })],
  });

  it("puts the longest wait first by default and PRs nobody waits on last", () => {
    // Catches the default order surfacing fresh or running work above stalled work.
    expect(
      urls(sortInboxPullRequests([running, shortWait, longWait], "waiting", "descending")),
    ).toEqual([longWait.url, shortWait.url, running.url]);
    expect(
      urls(sortInboxPullRequests([running, shortWait, longWait], "waiting", "ascending")),
    ).toEqual([running.url, shortWait.url, longWait.url]);
  });

  it("breaks ties by number, newest first, and puts untitled PRs last either way", () => {
    // Catches equal keys reordering between reads, or untitled PRs leading an A to Z list.
    const untitled = pr({ url: "https://git.example.com/acme/widgets/pull/9", title: null });
    const sameTitle = pr({ url: "https://git.example.com/acme/widgets/pull/5", title: "A" });
    for (const direction of ["ascending", "descending"] as const) {
      expect(
        urls(sortInboxPullRequests([untitled, shortWait, sameTitle], "title", direction)),
      ).toEqual([sameTitle.url, shortWait.url, untitled.url]);
    }
  });

  it("orders by number and title in either direction", () => {
    expect(
      urls(sortInboxPullRequests([longWait, shortWait, running], "number", "descending")),
    ).toEqual([shortWait.url, running.url, longWait.url]);
    expect(
      urls(sortInboxPullRequests([longWait, shortWait, running], "title", "ascending")),
    ).toEqual([shortWait.url, longWait.url, running.url]);
  });
});

describe("groupInboxPullRequests", () => {
  it("groups by follow-up: Agent stopped, then other open, then merged and closed", () => {
    // Catches stopped sessions sinking among the rest of the open PRs.
    const stopped = pr({
      url: "https://git.example.com/acme/widgets/pull/1",
      sessions: [inboxSession({ status: "failed" })],
    });
    const open = pr({ url: "https://git.example.com/acme/widgets/pull/2" });
    const merged = pr({ url: "https://git.example.com/acme/widgets/pull/3", state: "MERGED" });
    const groups = groupInboxPullRequests([merged, open, stopped], "follow_up", "New session");
    expect(groups.map((group) => [group.label, urls(group.pullRequests)])).toEqual([
      ["Agent stopped", [stopped.url]],
      ["Other open", [open.url]],
      ["Merged", [merged.url]],
    ]);
  });

  it("groups by repository A to Z, and lists everything in one group for None", () => {
    const gadgets = pr({ url: "https://git.example.com/acme/gadgets/pull/4" });
    const widgets = pr();
    expect(
      groupInboxPullRequests([widgets, gadgets], "repository", "New session").map(
        (group) => group.label,
      ),
    ).toEqual(["acme/gadgets", "acme/widgets"]);
    expect(groupInboxPullRequests([widgets, gadgets], "none", "New session")).toEqual([
      { key: "all", label: null, pullRequests: [widgets, gadgets] },
    ]);
    expect(groupInboxPullRequests([], "none", "New session")).toEqual([]);
  });

  it("groups by session under only the filtered session when one is set", () => {
    // Catches headings for other sessions whose rows would show only the filtered link.
    const shared = pr({
      sessions: [inboxSession(), inboxSession({ id: "conv_b", title: "Gadget work" })],
    });
    expect(
      groupInboxPullRequests([shared], "session", "New session", "conv_b").map((group) => [
        group.label,
        urls(group.pullRequests),
      ]),
    ).toEqual([["Gadget work", [shared.url]]]);
    expect(
      groupInboxPullRequests([shared], "session", "New session").map((group) => group.label),
    ).toEqual(["Widget work", "Gadget work"]);
  });
});
