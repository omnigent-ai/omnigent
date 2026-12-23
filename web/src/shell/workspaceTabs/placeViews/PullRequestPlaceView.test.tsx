// A pull request chosen from a tab's list alone opens on its overview, whatever section the
// tab's last pull request showed, full width until that tab shows the list beside it.

import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { PullRequestTabsMode } from "@/newPullRequestPage/shell/PullRequestPanel";

import type { PullRequestPlace } from "./placeViewActions";
import { resetPullRequestListBesideForTests } from "./pullRequestListBeside";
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
// Wide enough for the list beside a pull request, which jsdom's zero width never is.
vi.mock("@/hooks/useElementWidth", () => ({ useElementWidth: () => 1200 }));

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

/** The latest pull request panel's list toggle. */
function listToggle(): { shown: boolean; onToggle: () => void } {
  const mode = panels.tabsModes.findLast(
    (each): each is Extract<PullRequestTabsMode, { kind: "pull" }> =>
      (each as PullRequestTabsMode | undefined)?.kind === "pull",
  );
  if (!mode?.listToggle) throw new Error("No pull request with a list toggle");
  return mode.listToggle;
}

const listBeside = () => screen.queryByTestId("workspace-pull-request-list-beside");

function view(place: PullRequestPlace, onNavigate = vi.fn(), tabId = "tab_1") {
  const props = { conversationId: "conv_1", tabId, active: true, onNavigate, onOpen: vi.fn() };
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
  resetPullRequestListBesideForTests();
});

describe("the list beside a pull request opened from it", () => {
  const opened = { kind: "pull", url: OTHER, view: "summary", list: true } as const;

  it("is folded, so the pull request shows full width", () => {
    const { onNavigate, show } = view({ kind: "pulls" });
    act(() => openFromList()(OTHER));
    expect(onNavigate).toHaveBeenLastCalledWith(opened, { replace: false });
    show(opened);
    expect(listBeside()).toBeNull();
    expect(listToggle().shown).toBe(false);
  });

  it("shows once the person shows it, and stays shown for the tab's next pull request", () => {
    const { onNavigate, show } = view(opened);
    act(() => listToggle().onToggle());
    expect(listBeside()).not.toBeNull();
    expect(listToggle().shown).toBe(true);
    act(() => openFromList()(PR));
    const next = onNavigate.mock.lastCall![0] as PullRequestPlace;
    expect(next).toMatchObject({ kind: "pull", url: PR, list: true });
    show(next);
    expect(listBeside()).not.toBeNull();
    // Back to all of them and into another: the tab still shows the list.
    show({ kind: "pulls" });
    show(opened);
    expect(listBeside()).not.toBeNull();
  });

  it("folds again when the person hides it", () => {
    view(opened);
    act(() => listToggle().onToggle());
    act(() => listToggle().onToggle());
    expect(listBeside()).toBeNull();
  });

  it("is each tab's own: showing it in one tab leaves another folded", () => {
    view(opened, vi.fn(), "tab_1");
    act(() => listToggle().onToggle());
    cleanup();
    view(opened, vi.fn(), "tab_2");
    expect(listBeside()).toBeNull();
    cleanup();
    view(opened, vi.fn(), "tab_1");
    expect(listBeside()).not.toBeNull();
  });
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
    // Asked for, so the list stays the list even where the session has one pull request.
    expect(onNavigate).toHaveBeenLastCalledWith(
      { kind: "pulls", chosen: true },
      { replace: false },
    );
    expect(showPullRequests).not.toHaveBeenCalled();
  });
});
