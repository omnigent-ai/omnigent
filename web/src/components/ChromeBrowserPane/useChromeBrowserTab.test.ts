// Covers how the real rail hook settles Chrome tabs from the pane's reports.
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { takeChromeBrowserNewTabs } from "@/lib/chromeBrowserCommands";
import { writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import type { ChromeBrowserTab } from "./chromeBrowserProtocol";
import { resetChromeBrowserTabsForTests, useChromeBrowserTab } from "./useChromeBrowserTab";

const TABS = [
  { id: "t1", title: "Home", url: "https://example.com/" },
  { id: "t2", title: "Docs", url: "https://example.org/" },
];
const blank = (id: string) => ({ id, title: "about:blank", url: "about:blank" });

beforeEach(() => {
  localStorage.clear();
  resetChromeBrowserTabsForTests();
  writeSessionWorkspaceState("conv_h", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
});
afterEach(() => {
  takeChromeBrowserNewTabs("conv_h");
});

/** A new tab sent on a connection that went, then the next connection's first report. */
function settleAfterReconnect(url: string | undefined, tabsAfter: ChromeBrowserTab[]) {
  const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
  const results: unknown[] = [];
  act(() => result.current.openTab(url === undefined ? {} : { url }, (each) => results.push(each)));
  act(() => result.current.markNewTabSent());
  act(() =>
    result.current.applyReport({
      tabs: tabsAfter,
      shownTabId: tabsAfter[0]?.id ?? null,
      tabControls: true,
      firstOfConnection: true,
    }),
  );
  return { results, rail: result.current };
}

describe("useChromeBrowserTab after a reconnect", () => {
  it.each([
    ["the one blank tab, for a blank one", undefined, [...TABS, blank("n1")], { ok: true }],
    [
      "two blank tabs, for a blank one",
      undefined,
      [...TABS, blank("n1"), blank("n2")],
      { ok: false, reason: "failed" },
    ],
    [
      "the page asked for among pages of its site",
      "https://example.net/a",
      [
        ...TABS,
        { id: "n1", title: "A", url: "https://example.net/a" },
        { id: "n2", title: "B", url: "https://example.net/b" },
      ],
      { ok: true },
    ],
    [
      "two other pages of its site",
      "https://example.net/a",
      [
        ...TABS,
        { id: "n1", title: "X", url: "https://example.net/x" },
        { id: "n2", title: "Y", url: "https://example.net/y" },
      ],
      { ok: false, reason: "failed" },
    ],
    ["nothing new", "https://example.net/a", TABS, { ok: false, reason: "failed" }],
    // After a Chrome restart its own blank tab can't be told from one asked for.
    [
      "only Chrome's blank tab after a restart",
      undefined,
      [blank("b9")],
      { ok: false, reason: "failed" },
    ],
    [
      "only Chrome's blank tab after a restart, for a page",
      "https://example.net/a",
      [blank("b9")],
      { ok: false, reason: "failed" },
    ],
  ])("settles a new tab when the host has %s", (_case, url, tabsAfter, expected) => {
    const { results, rail } = settleAfterReconnect(url, tabsAfter);

    expect(results).toEqual([expected]);
    expect(rail.opening.some((tab) => tab.url === url && !tab.restoreId)).toBe(false);
  });
});

describe("useChromeBrowserTab picks and restores", () => {
  const report = (
    rail: ReturnType<typeof useChromeBrowserTab>,
    tabs: ChromeBrowserTab[],
    shownTabId: string,
    firstOfConnection = false,
  ) => act(() => rail.applyReport({ tabs, shownTabId, tabControls: true, firstOfConnection }));

  it("keeps no pick for the tab already on screen, so the host can move on", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, TABS, "t1");

    act(() => result.current.select("t1"));
    expect(result.current.pickedTabId).toBeNull();
    report(result.current, TABS, "t2");

    expect(result.current.selectedTabId).toBe("t2");
  });

  it("reopens each of two remembered tabs at one address, one per open tab", () => {
    const same = { title: "Docs", url: "https://example.org/" };
    writeSessionWorkspaceState("conv_h", {
      chromeBrowserOpen: true,
      chromeBrowserTabs: [
        { id: "d1", ...same },
        { id: "d2", ...same },
      ],
    });
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    // Lost on a restart, then one of the two reopened before its answer went missing.
    report(result.current, [blank("b0")], "b0", true);
    takeChromeBrowserNewTabs("conv_h");
    resetChromeBrowserTabsForTests();
    const reloaded = renderHook(() => useChromeBrowserTab("conv_h")).result;
    report(reloaded.current, [blank("b0"), { id: "n1", ...same }], "n1", true);

    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([{ url: "https://example.org/" }]);
  });

  it("reopens the second of two tabs at one address when one reopened before a drop", () => {
    const same = { title: "Docs", url: "https://example.org/" };
    writeSessionWorkspaceState("conv_h", {
      chromeBrowserOpen: true,
      chromeBrowserTabs: [
        { id: "d1", ...same },
        { id: "d2", ...same },
      ],
    });
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    // Lost on a restart; both are asked for, and the stream drops after one opened.
    report(result.current, [blank("b0")], "b0", true);
    expect(takeChromeBrowserNewTabs("conv_h")).toHaveLength(2);
    act(() => result.current.markNewTabSent());
    act(() => result.current.markNewTabSent());
    report(result.current, [blank("b0"), { id: "n1", ...same }], "n1", true);

    // The one tab answered one of them; the other is asked for again.
    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([{ url: "https://example.org/" }]);
  });
});
