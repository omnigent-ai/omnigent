// A pull request chosen from a tab's list alone opens on its overview, whatever section the
// tab's last pull request showed.

import { act, cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { PullRequestTabsMode } from "@/newPullRequestPage/shell/PullRequestPanel";

import type { PullRequestPlace } from "./placeViewActions";
import { PullRequestPlaceView } from "./PullRequestPlaceView";

const panels = vi.hoisted(() => ({ tabsModes: [] as unknown[] }));
const showPullRequests = vi.hoisted(() => vi.fn());

vi.mock("@/shell/SidebarPullRequestPanel", () => ({
  SidebarPullRequestPanel: ({ tabsMode }: { tabsMode?: unknown }) => {
    panels.tabsModes.push(tabsMode);
    return null;
  },
}));
vi.mock("@/shell/FileViewerContext", () => ({ useShowPullRequests: () => showPullRequests }));

const PR = "https://github.com/acme/app/pull/1";
const OTHER = "https://github.com/acme/app/pull/2";

/** The latest list's row opener, as the panel the list shows receives it. */
function openFromList(): Extract<PullRequestTabsMode, { kind: "overview" }>["onOpenPullRequest"] {
  const mode = panels.tabsModes.findLast(
    (each): each is Extract<PullRequestTabsMode, { kind: "overview" }> =>
      (each as PullRequestTabsMode | undefined)?.kind === "overview",
  );
  if (!mode) throw new Error("No list rendered");
  return mode.onOpenPullRequest;
}

/** The latest pull request panel's way back to all of them. */
function showAllPullRequests(): () => void {
  const mode = panels.tabsModes.findLast(
    (each): each is Extract<PullRequestTabsMode, { kind: "pull" }> =>
      (each as PullRequestTabsMode | undefined)?.kind === "pull",
  );
  if (!mode?.onShowAllPullRequests) throw new Error("No pull request with All pull requests");
  return mode.onShowAllPullRequests;
}

function view(place: PullRequestPlace, onNavigate = vi.fn()) {
  const props = { conversationId: "conv_1", active: true, onNavigate, onOpen: vi.fn() };
  const rendered = render(<PullRequestPlaceView {...props} place={place} />);
  return {
    onNavigate,
    show: (next: PullRequestPlace) =>
      rendered.rerender(<PullRequestPlaceView {...props} place={next} />),
  };
}

afterEach(() => {
  cleanup();
  panels.tabsModes = [];
  showPullRequests.mockReset();
});

describe("a pull request chosen from the tab's list alone", () => {
  it("opens on its overview, though the tab's last pull request showed its commits", () => {
    const { onNavigate, show } = view({ kind: "pull", url: PR, view: "commits", list: true });
    show({ kind: "pulls" });
    act(() => openFromList()(OTHER));
    expect(onNavigate).toHaveBeenLastCalledWith(
      { kind: "pull", url: OTHER, view: "summary", list: true },
      { replace: false },
    );
  });

  it("opens its own tab on its overview from a ⌘-click", () => {
    const { show } = view({ kind: "pull", url: PR, view: "changes", list: true });
    show({ kind: "pulls" });
    act(() => openFromList()(OTHER, { background: true }));
    expect(showPullRequests).toHaveBeenCalledWith(
      { kind: "pull", url: OTHER, view: "summary" },
      { classic: "stay", background: true },
    );
  });
});

describe("All pull requests from a pull request's tab", () => {
  it.each([
    ["opened on its own, from a link or ⌘-click", { kind: "pull", url: PR, view: "changes" }],
    ["showing the list beside it", { kind: "pull", url: PR, view: "changes", list: true }],
  ] as const)("steps the same tab to the list when %s, so Back returns", (_case, place) => {
    const { onNavigate } = view(place);
    act(() => showAllPullRequests()());
    expect(onNavigate).toHaveBeenLastCalledWith({ kind: "pulls" }, { replace: false });
    expect(showPullRequests).not.toHaveBeenCalled();
  });
});
