// The Pull requests page's model: merging pages, state filters, follow-up signals,
// sorting and grouping.
import { describe, expect, it } from "vitest";

import type { PullRequestsPageItem, PullRequestsPageSession } from "./pullRequestsPageApi";
import {
  groupPullRequestsPageItems,
  isAgentStopped,
  matchesStateFilter,
  mergePullRequestsPages,
  pullRequestLocation,
  sessionFollowUp,
  sortPullRequestsPageItems,
} from "./pullRequestsPage";

function prSession(overrides: Partial<PullRequestsPageSession> = {}) {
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
  } satisfies PullRequestsPageSession;
}

function pr(overrides: Partial<PullRequestsPageItem> = {}): PullRequestsPageItem {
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
    sessions: [prSession()],
    ...overrides,
  };
}

const urls = (prs: readonly PullRequestsPageItem[]) => prs.map((item) => item.url);

describe("mergePullRequestsPages", () => {
  it("joins a PR's sessions across pages once each, keeping the most recent state check", () => {
    // Catches a PR on two pages listed twice, a session doubled, or an older page's
    // stale state winning over a newer check.
    const older = pr({
      title: null,
      state: "OPEN",
      state_checked_at: 100,
      last_seen_at: 500,
      sessions: [prSession({ id: "conv_a" })],
    });
    const newer = pr({
      title: "Fix the widget, v2",
      state: "MERGED",
      state_checked_at: 200,
      last_seen_at: 300,
      sessions: [prSession({ id: "conv_a" }), prSession({ id: "conv_b" })],
    });
    const other = pr({ url: "https://git.example.com/acme/widgets/pull/13" });
    const merged = mergePullRequestsPages([[older, other], [newer]]);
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
        prSession({ id: "conv_d", updated_at: 100 }),
        prSession({ id: "conv_c", updated_at: 100 }),
      ],
    });
    const second = pr({
      sessions: [
        prSession({ id: "conv_b", updated_at: 300 }),
        prSession({ id: "conv_a", updated_at: 200 }),
      ],
    });
    const [merged] = mergePullRequestsPages([[first], [second]]);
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
    expect(isAgentStopped(prSession({ status: "idle" }))).toBe(false);
    expect(isAgentStopped(prSession({ status: "idle", run_interrupted_at: 1 }))).toBe(true);
    expect(isAgentStopped(prSession({ status: "waiting", run_interrupted_at: 1 }))).toBe(true);
    expect(isAgentStopped(prSession({ status: "running", run_interrupted_at: 1 }))).toBe(false);
    expect(isAgentStopped(prSession({ status: "failed" }))).toBe(true);
    expect(isAgentStopped(prSession({ status: "running", runner_online: false }))).toBe(true);
    expect(isAgentStopped(prSession({ status: "running", runner_online: null }))).toBe(false);
    expect(isAgentStopped(prSession({ status: "waiting" }))).toBe(false);
  });

  it("shows Idle for an idle session beside an open PR, and nothing for a merged one", () => {
    const idle = prSession({ status: "idle", updated_at: 1_700_000_000 });
    expect(sessionFollowUp(pr(), idle)).toEqual({ kind: "idle", since: 1_700_000_000 });
    expect(sessionFollowUp(pr(), prSession({ status: "running" }))).toBeNull();
    expect(sessionFollowUp(pr({ state: "MERGED" }), idle)).toBeNull();
    expect(sessionFollowUp(pr({ state: "CLOSED" }), prSession({ status: "failed" }))).toBeNull();
    expect(sessionFollowUp(pr(), prSession({ status: "failed" }))).toEqual({ kind: "stopped" });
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

describe("sortPullRequestsPageItems", () => {
  const longWait = pr({
    url: "https://git.example.com/acme/widgets/pull/1",
    title: "B",
    sessions: [prSession({ updated_at: 1_000 })],
  });
  const shortWait = pr({
    url: "https://git.example.com/acme/widgets/pull/3",
    title: "A",
    sessions: [prSession({ updated_at: 5_000 })],
  });
  const running = pr({
    url: "https://git.example.com/acme/widgets/pull/2",
    title: "C",
    sessions: [prSession({ status: "running", updated_at: 100 })],
  });

  it("puts the longest wait first by default and PRs nobody waits on last", () => {
    // Catches the default order surfacing fresh or running work above stalled work.
    expect(
      urls(sortPullRequestsPageItems([running, shortWait, longWait], "waiting", "descending")),
    ).toEqual([longWait.url, shortWait.url, running.url]);
    expect(
      urls(sortPullRequestsPageItems([running, shortWait, longWait], "waiting", "ascending")),
    ).toEqual([running.url, shortWait.url, longWait.url]);
  });

  it("breaks ties by number, newest first, and puts untitled PRs last either way", () => {
    // Catches equal keys reordering between reads, or untitled PRs leading an A to Z list.
    const untitled = pr({ url: "https://git.example.com/acme/widgets/pull/9", title: null });
    const sameTitle = pr({ url: "https://git.example.com/acme/widgets/pull/5", title: "A" });
    for (const direction of ["ascending", "descending"] as const) {
      expect(
        urls(sortPullRequestsPageItems([untitled, shortWait, sameTitle], "title", direction)),
      ).toEqual([sameTitle.url, shortWait.url, untitled.url]);
    }
  });

  it("orders by number and title in either direction", () => {
    expect(
      urls(sortPullRequestsPageItems([longWait, shortWait, running], "number", "descending")),
    ).toEqual([shortWait.url, running.url, longWait.url]);
    expect(
      urls(sortPullRequestsPageItems([longWait, shortWait, running], "title", "ascending")),
    ).toEqual([shortWait.url, longWait.url, running.url]);
  });
});

describe("groupPullRequestsPageItems", () => {
  it("groups by follow-up: Agent stopped, then other open, then merged and closed", () => {
    // Catches stopped sessions sinking among the rest of the open PRs.
    const stopped = pr({
      url: "https://git.example.com/acme/widgets/pull/1",
      sessions: [prSession({ status: "failed" })],
    });
    const open = pr({ url: "https://git.example.com/acme/widgets/pull/2" });
    const merged = pr({ url: "https://git.example.com/acme/widgets/pull/3", state: "MERGED" });
    const groups = groupPullRequestsPageItems([merged, open, stopped], "follow_up", "New session");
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
      groupPullRequestsPageItems([widgets, gadgets], "repository", "New session").map(
        (group) => group.label,
      ),
    ).toEqual(["acme/gadgets", "acme/widgets"]);
    expect(groupPullRequestsPageItems([widgets, gadgets], "none", "New session")).toEqual([
      { key: "all", label: null, pullRequests: [widgets, gadgets] },
    ]);
    expect(groupPullRequestsPageItems([], "none", "New session")).toEqual([]);
  });

  it("groups by session under only the filtered session when one is set", () => {
    // Catches headings for other sessions whose rows would show only the filtered link.
    const shared = pr({
      sessions: [prSession(), prSession({ id: "conv_b", title: "Gadget work" })],
    });
    expect(
      groupPullRequestsPageItems([shared], "session", "New session", "conv_b").map((group) => [
        group.label,
        urls(group.pullRequests),
      ]),
    ).toEqual([["Gadget work", [shared.url]]]);
    expect(
      groupPullRequestsPageItems([shared], "session", "New session").map((group) => group.label),
    ).toEqual(["Widget work", "Gadget work"]);
  });
});
