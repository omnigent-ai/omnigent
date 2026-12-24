// Covers how the real rail hook settles Chrome tabs from the pane's reports.
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  type ChromeBrowserTabsReport,
  takeChromeBrowserCloses,
  takeChromeBrowserNewTabs,
} from "@/lib/chromeBrowserCommands";
import { writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import type { ChromeBrowserTab, TabRequestAnswers } from "./chromeBrowserProtocol";
import {
  deriveChromeRailTabs,
  resetChromeBrowserTabsForTests,
  useChromeBrowserTab,
} from "./useChromeBrowserTab";

const TABS = [
  { id: "t1", title: "Home", url: "https://example.com/" },
  { id: "t2", title: "Docs", url: "https://example.org/" },
];
const blank = (id: string) => ({ id, title: "about:blank", url: "about:blank" });
const NONE: TabRequestAnswers = { opened: {}, failed: [] };

beforeEach(() => {
  localStorage.clear();
  resetChromeBrowserTabsForTests();
  writeSessionWorkspaceState("conv_h", { chromeBrowserOpen: true, chromeBrowserTabs: TABS });
});
afterEach(() => {
  takeChromeBrowserNewTabs("conv_h");
  takeChromeBrowserCloses("conv_h");
});

type Rail = ReturnType<typeof useChromeBrowserTab>;

const report = (
  rail: Rail,
  tabs: ChromeBrowserTab[],
  shownTabId: string | null,
  options: Partial<ChromeBrowserTabsReport> = {},
) =>
  act(() =>
    rail.applyReport({
      tabs,
      shownTabId,
      tabControls: true,
      firstOfConnection: false,
      requests: NONE,
      ...options,
    }),
  );

/** Send the queued new tabs, as a live pane does; returns them. */
function sendQueued(rail: () => Rail) {
  const sent = takeChromeBrowserNewTabs("conv_h");
  for (const tab of sent) act(() => rail().markNewTabSent(tab.requestId));
  return sent;
}

describe("useChromeBrowserTab with a host that answers new tabs by request", () => {
  function sentNewTab(url?: string) {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, TABS, "t1", { firstOfConnection: true });
    const results: unknown[] = [];
    act(() =>
      result.current.openTab(url === undefined ? {} : { url }, (each) => results.push(each)),
    );
    const [sent] = sendQueued(() => result.current);
    return { rail: () => result.current, results, requestId: sent.requestId ?? "" };
  }

  it.each([
    [
      "opened it",
      (id: string) => ({ opened: { [id]: "n1" }, failed: [] }),
      { ok: true, tabId: "n1" },
    ],
    [
      "opened none",
      (id: string) => ({ opened: {}, failed: [id] }),
      { ok: false, reason: "failed" },
    ],
  ])("settles a new tab once the host says it %s", (_case, answers, expected) => {
    const { rail, results, requestId } = sentNewTab();

    // A blank tab of the host's own is no answer; only the request's is.
    report(rail(), [...TABS, blank("n1"), blank("n2")], "t1", {
      requests: answers(requestId),
    });

    expect(results).toEqual([expected]);
    expect(rail().opening).toEqual([]);
    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([]);
  });

  it("answers each of two new tabs with its own host tab, by request id", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, TABS, "t1", { firstOfConnection: true });
    const results: unknown[] = [];
    let keys: string[] = [];
    act(() => {
      keys = [
        result.current.openTab({ url: "https://example.net/" }, (each) => results.push(each)),
        result.current.openTab({ url: "https://example.edu/" }, (each) => results.push(each)),
      ];
    });
    const [first, second] = sendQueued(() => result.current);

    expect(keys).toEqual(result.current.opening.map((tab) => tab.key));
    // Each answer names its own tab, whatever order the host lists them in.
    report(result.current, [...TABS, blank("n2"), blank("n1")], "t1", {
      requests: {
        opened: { [second.requestId ?? ""]: "n1", [first.requestId ?? ""]: "n2" },
        failed: [],
      },
    });

    expect(results).toEqual([
      { ok: true, tabId: "n2" },
      { ok: true, tabId: "n1" },
    ]);
  });

  it("gives up on a new tab sent on a connection that dropped, asking for it no more", () => {
    const { rail, results } = sentNewTab("https://example.net/");

    // The new connection can't answer the old one's request; the tab it opened is listed.
    const net = { id: "n1", title: "Net", url: "https://example.net/" };
    report(rail(), [...TABS, net], "t1", { firstOfConnection: true });

    expect(results).toEqual([{ ok: false, reason: "failed" }]);
    expect(rail().opening).toEqual([]);
    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([]);
    expect(rail().tabs?.map((tab) => tab.id)).toEqual(["t1", "t2", "n1"]);
  });

  it("closes a new tab taken off the rail once the host says which it is", () => {
    const { rail, requestId } = sentNewTab();
    act(() => rail().cancelOpening(rail().opening[0].key));

    report(rail(), [...TABS, blank("n1")], "t1", {
      requests: { opened: { [requestId]: "n1" }, failed: [] },
    });

    expect(takeChromeBrowserCloses("conv_h")).toEqual(["n1"]);
    expect(rail().tabs?.map((tab) => tab.id)).toEqual(["t1", "t2"]);
  });
});

describe("useChromeBrowserTab closing a new tab taken off the rail", () => {
  it.each([
    ["still blank", undefined, blank("n1"), true],
    [
      "still at the page asked for",
      "https://example.net/a",
      { id: "n1", title: "A", url: "https://example.net/a#top" },
      true,
    ],
    [
      "at another page since",
      "https://example.net/a",
      { id: "n1", title: "B", url: "https://example.net/b" },
      false,
    ],
    [
      "used since, though asked for blank",
      undefined,
      { id: "n1", title: "B", url: "https://example.net/b" },
      false,
    ],
  ])("closes its tab only while unused: %s", (_case, url, tabNow, closes) => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, TABS, "t1", { firstOfConnection: true });
    act(() => result.current.openTab(url === undefined ? {} : { url }));
    const [sent] = sendQueued(() => result.current);
    act(() => result.current.cancelOpening(result.current.opening[0].key));

    report(result.current, [...TABS, tabNow], "t1", {
      requests: { opened: { [sent.requestId]: "n1" }, failed: [] },
    });

    expect(takeChromeBrowserCloses("conv_h")).toEqual(closes ? ["n1"] : []);
  });
});

describe("useChromeBrowserTab with an older host", () => {
  it("leaves the rail one Chrome browser tab, turning down its new tabs", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    const results: unknown[] = [];
    act(() => result.current.openTab({}, (each) => results.push(each)));

    report(result.current, [...TABS, blank("n1")], "t1", { tabControls: false });

    expect(results).toEqual([{ ok: false, reason: "unsupported" }]);
    expect(result.current.tabs).toBeUndefined();
    expect(result.current.opening).toEqual([]);
  });
});

describe("useChromeBrowserTab picks", () => {
  it("keeps no pick for the tab already on screen, so the host can move on", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, TABS, "t1");

    act(() => result.current.select("t1"));
    expect(result.current.pickedTabId).toBeNull();
    report(result.current, TABS, "t2");

    expect(result.current.selectedTabId).toBe("t2");
  });

  it("shows the host's one tab after a Stop, reopening none of the remembered ones", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, TABS, "t1", { firstOfConnection: true });

    // After a Stop, or a Chrome restart, the host has just the session's blank tab.
    report(result.current, [blank("b0")], "b0", { firstOfConnection: true });

    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([]);
    expect(result.current.opening).toEqual([]);
    expect(result.current.tabs?.map((tab) => tab.id)).toEqual(["b0"]);
    expect(result.current.selectedTabId).toBe("b0");
  });
});

describe("deriveChromeRailTabs", () => {
  const opening = [{ key: "opening-1", title: " ", url: undefined }] as Rail["opening"];

  it.each([
    ["not allowed", { open: true, tabs: TABS, opening }, false, []],
    ["not open", { open: false, tabs: TABS, opening }, true, []],
    [
      "listed tabs, then openings",
      { open: true, tabs: TABS, opening },
      true,
      ["chrome-tab:t1", "chrome-tab:t2", "chrome-opening:opening-1"],
    ],
    [
      "an empty list with openings",
      { open: true, tabs: [], opening },
      true,
      ["chrome-opening:opening-1"],
    ],
    ["an empty list", { open: true, tabs: [], opening: [] }, true, ["chrome-browser"]],
    [
      "an older host",
      { open: true, tabs: undefined, opening },
      true,
      ["chrome-browser", "chrome-opening:opening-1"],
    ],
  ])("derives %s", (_case, rail, allowed, keys) => {
    expect(deriveChromeRailTabs(rail, allowed).map((tab) => tab.key)).toEqual(keys);
  });

  it("labels tabs by page and a blank opening as New tab", () => {
    const tabs = deriveChromeRailTabs({ open: true, tabs: TABS, opening }, true);
    expect(tabs.map((tab) => tab.label)).toEqual(["Home", "Docs", "New tab"]);
  });
});
