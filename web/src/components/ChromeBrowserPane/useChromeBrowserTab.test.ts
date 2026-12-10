// Covers how the real rail hook settles Chrome tabs from the pane's reports.
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  type ChromeBrowserTabsReport,
  takeChromeBrowserCloses,
  takeChromeBrowserNewTabs,
} from "@/lib/chromeBrowserCommands";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import type { ChromeBrowserTab, TabRequestAnswers } from "./chromeBrowserProtocol";
import { resetChromeBrowserTabsForTests, useChromeBrowserTab } from "./useChromeBrowserTab";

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
  function sentBeforeADrop(url?: string) {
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
    ["opened it", (id: string) => ({ opened: { [id]: "n1" }, failed: [] }), { ok: true }],
    [
      "opened none",
      (id: string) => ({ opened: {}, failed: [id] }),
      { ok: false, reason: "failed" },
    ],
  ])(
    "settles a new tab sent before a drop once the host says it %s",
    (_case, answers, expected) => {
      const { rail, results, requestId } = sentBeforeADrop();

      // A blank tab of the host's own is no answer; only the request's is.
      report(rail(), [...TABS, blank("n1"), blank("n2")], "t1", {
        firstOfConnection: true,
        requests: answers(requestId),
      });

      expect(results).toEqual([expected]);
      expect(rail().opening).toEqual([]);
      expect(takeChromeBrowserNewTabs("conv_h")).toEqual([]);
    },
  );

  it("asks again, by the same request, for a new tab the host hasn't answered", () => {
    const { rail, results, requestId } = sentBeforeADrop("https://example.net/");

    report(rail(), [...TABS, { id: "n1", title: "Net", url: "https://example.net/" }], "t1", {
      firstOfConnection: true,
    });

    expect(results).toEqual([]);
    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([
      { url: "https://example.net/", requestId },
    ]);
  });

  it("settles a request whose new tab was listed before reconnect", () => {
    const { rail, results, requestId } = sentBeforeADrop();
    // The host lists the new tab while still showing the old one, then the stream drops.
    report(rail(), [...TABS, blank("n1")], "t1");

    report(rail(), [...TABS, blank("n1")], "t1", {
      firstOfConnection: true,
      requests: { opened: { [requestId]: "n1" }, failed: [] },
    });

    expect(results).toEqual([{ ok: true }]);
    expect(rail().pickedTabId).toBe("n1");
  });

  it("closes a new tab taken off the rail once the host says which it is", () => {
    const { rail, requestId } = sentBeforeADrop();
    act(() => rail().cancelOpening(rail().opening[0].key));

    report(rail(), [...TABS, blank("n1")], "t1", {
      requests: { opened: { [requestId]: "n1" }, failed: [] },
    });

    expect(takeChromeBrowserCloses("conv_h")).toEqual(["n1"]);
  });
});

describe("useChromeBrowserTab with an older host", () => {
  it.each([
    ["the one blank tab", [...TABS, blank("n1")]],
    ["nothing new", TABS],
  ])("turns down a new tab sent before a drop, whatever the host has: %s", (_case, tabsAfter) => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    const results: unknown[] = [];
    act(() => result.current.openTab({}, (each) => results.push(each)));
    sendQueued(() => result.current);

    report(result.current, tabsAfter, "t1", { firstOfConnection: true, requests: undefined });

    // It can't say which tab is the one asked for, so none is taken for it.
    expect(results).toEqual([{ ok: false, reason: "failed" }]);
    expect(result.current.opening).toEqual([]);
    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([]);
  });

  it("settles a new tab by the tab it shows next on the same connection", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    const results: unknown[] = [];
    act(() => result.current.openTab({}, (each) => results.push(each)));
    sendQueued(() => result.current);

    report(result.current, [...TABS, blank("n1")], "n1", {
      requests: undefined,
      openedTabId: "n1",
    });

    expect(results).toEqual([{ ok: true }]);
  });
});

describe("useChromeBrowserTab picks and restores", () => {
  it("keeps no pick for the tab already on screen, so the host can move on", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, TABS, "t1");

    act(() => result.current.select("t1"));
    expect(result.current.pickedTabId).toBeNull();
    report(result.current, TABS, "t2");

    expect(result.current.selectedTabId).toBe("t2");
  });

  const same = { title: "Docs", url: "https://example.org/" };
  function twoRememberedAtOneAddress() {
    writeSessionWorkspaceState("conv_h", {
      chromeBrowserOpen: true,
      chromeBrowserTabs: [
        { id: "d1", ...same },
        { id: "d2", ...same },
      ],
    });
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    // Lost on a restart: both are asked for.
    report(result.current, [blank("b0")], "b0", { firstOfConnection: true });
    const sent = sendQueued(() => result.current);
    expect(sent.map((tab) => tab.url)).toEqual([same.url, same.url]);
    return { rail: () => result.current, sent };
  }

  it("reopens each of two remembered tabs at one address once, across a reload", () => {
    const { sent } = twoRememberedAtOneAddress();
    // One opened, and the page reloaded before hearing so.
    resetChromeBrowserTabsForTests();
    const reloaded = renderHook(() => useChromeBrowserTab("conv_h")).result;
    report(reloaded.current, [blank("b0"), { id: "n1", ...same }], "n1", {
      firstOfConnection: true,
      requests: { opened: { [sent[0].requestId ?? ""]: "n1" }, failed: [] },
    });

    // Only the other is asked for, by its own request again.
    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([sent[1]]);
  });

  it("reopens the second of two tabs at one address when one reopened before a drop", () => {
    const { rail, sent } = twoRememberedAtOneAddress();

    report(rail(), [blank("b0"), { id: "n1", ...same }], "n1", {
      firstOfConnection: true,
      requests: { opened: { [sent[0].requestId ?? ""]: "n1" }, failed: [] },
    });

    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([sent[1]]);
  });

  it.each(["reconnect", "reload"])(
    "does not close a former replacement blank after the user navigates it (%s)",
    (how) => {
      writeSessionWorkspaceState("conv_h", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: [TABS[0]],
      });
      const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
      report(result.current, [blank("b0")], "b0", { firstOfConnection: true });
      const [first] = sendQueued(() => result.current);
      // Reopening Home fails, and the user goes somewhere in the host's blank tab.
      const failed = { opened: {}, failed: [first.requestId ?? ""] };
      report(result.current, [blank("b0")], "b0", { requests: failed });
      const used = { id: "b0", title: "Notes", url: "https://example.net/" };
      report(result.current, [used], "b0", { requests: failed });

      let rail = () => result.current;
      if (how === "reload") {
        resetChromeBrowserTabsForTests();
        const reloaded = renderHook(() => useChromeBrowserTab("conv_h")).result;
        rail = () => reloaded.current;
      }
      report(rail(), [used], "b0", { firstOfConnection: true, requests: failed });
      const [retry] = sendQueued(rail);
      expect(retry).toEqual({ url: "https://example.com/", requestId: expect.any(String) });
      expect(retry.requestId).not.toBe(first.requestId);
      report(rail(), [used, { ...TABS[0], id: "n1" }], "n1", {
        requests: { opened: { [retry.requestId ?? ""]: "n1" }, failed: failed.failed },
      });

      expect(takeChromeBrowserCloses("conv_h")).toEqual([]);
      expect(rail().tabs?.map((tab) => tab.id)).toEqual(["b0", "n1"]);
      expect(readSessionWorkspaceState("conv_h").replacingChromeBrowserTabs).toEqual([]);
    },
  );
});
