import { act, renderHook } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  onlyLinkedPullRequest,
  pullRequestListChosen,
  pullRequestListShownNow,
  resetPullRequestListBesideForTests,
  sessionPullRequestsTarget,
  showSessionPullRequests,
  usePullRequestListShown,
} from "./pullRequestListBeside";

const PR = "https://github.com/o/r/pull/12";
const OTHER = "https://github.com/o/r/pull/13";

beforeEach(() => resetPullRequestListBesideForTests());

const shown = (sessionId = "conv_1", tabId = "tab_1") =>
  renderHook(() => usePullRequestListShown(sessionId, tabId)).result;

describe("the one linked pull request", () => {
  it("is the session's only PR, and none with none or several", () => {
    expect(onlyLinkedPullRequest([PR])).toBe(PR);
    expect(onlyLinkedPullRequest([])).toBeNull();
    expect(onlyLinkedPullRequest([PR, OTHER])).toBeNull();
  });

  it("opens on its own with the list folded beside it, while several open the list itself", () => {
    expect(sessionPullRequestsTarget([PR])).toEqual({
      kind: "pull",
      url: PR,
      list: true,
      overview: true,
    });
    expect(sessionPullRequestsTarget([PR, OTHER])).toEqual({ kind: "overview" });
    expect(sessionPullRequestsTarget([])).toEqual({ kind: "overview" });
  });

  it("opens the list, not one PR's details, when a sub-agent's PR is among them", () => {
    const scope = { includesSubAgent: true };
    expect(sessionPullRequestsTarget([PR], scope)).toEqual({ kind: "overview" });
    expect(sessionPullRequestsTarget([PR, OTHER], scope)).toEqual({ kind: "overview" });
    expect(sessionPullRequestsTarget([PR], { includesSubAgent: false })).toEqual({
      kind: "pull",
      url: PR,
      list: true,
      overview: true,
    });
  });
});

describe("a tab's list beside its pull request", () => {
  it("is folded until the person shows it in that tab", () => {
    const result = shown();
    expect(result.current).toBe(false);
    act(() => pullRequestListChosen("conv_1", "tab_1", true));
    expect(result.current).toBe(true);
    expect(pullRequestListShownNow("conv_1", "tab_1")).toBe(true);
    act(() => pullRequestListChosen("conv_1", "tab_1", false));
    expect(result.current).toBe(false);
  });

  it("is each tab's own, in each session", () => {
    act(() => pullRequestListChosen("conv_1", "tab_1", true));
    expect(shown("conv_1", "tab_2").current).toBe(false);
    expect(shown("conv_2", "tab_1").current).toBe(false);
    expect(pullRequestListShownNow("conv_1", "tab_2")).toBe(false);
  });

  it("follows a reader's new tab or session at once, and ignores its former one", () => {
    const reader = (initialProps: { sessionId: string; tabId: string }) =>
      renderHook(({ sessionId, tabId }) => usePullRequestListShown(sessionId, tabId), {
        initialProps,
      });
    const byTab = reader({ sessionId: "conv_1", tabId: "tab_1" });
    const bySession = reader({ sessionId: "conv_1", tabId: "tab_1" });
    act(() => pullRequestListChosen("conv_1", "tab_2", true));
    act(() => pullRequestListChosen("conv_2", "tab_1", true));
    expect(byTab.result.current).toBe(false);
    expect(bySession.result.current).toBe(false);

    byTab.rerender({ sessionId: "conv_1", tabId: "tab_2" });
    bySession.rerender({ sessionId: "conv_2", tabId: "tab_1" });
    expect(byTab.result.current).toBe(true);
    expect(bySession.result.current).toBe(true);

    // Their own keys' writes reach them; a write to the key they both left reaches neither.
    act(() => pullRequestListChosen("conv_1", "tab_2", false));
    expect(byTab.result.current).toBe(false);
    expect(bySession.result.current).toBe(true);
    act(() => pullRequestListChosen("conv_2", "tab_1", false));
    expect(bySession.result.current).toBe(false);
    act(() => pullRequestListChosen("conv_1", "tab_1", true));
    expect(byTab.result.current).toBe(false);
    expect(bySession.result.current).toBe(false);
  });
});

describe("showSessionPullRequests", () => {
  it("opens the only PR on Overview, leaving each tab's list as it is", () => {
    const show = vi.fn();
    act(() => pullRequestListChosen("conv_1", "tab_1", true));
    act(() => showSessionPullRequests(show, "conv_1", [PR], { classic: "open" }));
    expect(show).toHaveBeenCalledWith(
      { kind: "pull", url: PR, list: true, overview: true },
      { classic: "open" },
    );
    expect(shown().current).toBe(true);
    expect(shown("conv_1", "tab_2").current).toBe(false);
  });

  it("opens all of several", () => {
    const show = vi.fn();
    act(() => showSessionPullRequests(show, "conv_1", [PR, OTHER], { classic: "open" }));
    expect(show).toHaveBeenCalledWith({ kind: "overview" }, { classic: "open" });
  });

  it("opens the list for a sub-agent's only PR", () => {
    const show = vi.fn();
    act(() =>
      showSessionPullRequests(
        show,
        "conv_1",
        [PR],
        { classic: "open" },
        { includesSubAgent: true },
      ),
    );
    expect(show).toHaveBeenCalledWith({ kind: "overview" }, { classic: "open" });
  });

  it("opens the overview without a session to remember for", () => {
    const show = vi.fn();
    showSessionPullRequests(show, null, [PR], { classic: "open" });
    expect(show).toHaveBeenCalledWith({ kind: "overview" }, { classic: "open" });
  });
});
