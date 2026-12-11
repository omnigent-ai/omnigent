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
/** The host's name for the generation of the session's tabs its reports come from. */
let generation: string | undefined = "g1";
/** The host drops the session's tabs, as on a Stop, and names their next generation anew. */
const hostDropsTheTabs = () => {
  generation = "g2";
};

beforeEach(() => {
  localStorage.clear();
  resetChromeBrowserTabsForTests();
  generation = "g1";
  writeSessionWorkspaceState("conv_h", {
    chromeBrowserOpen: true,
    chromeBrowserTabs: TABS,
    chromeBrowserTabsGeneration: "g1",
  });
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
      ...(generation !== undefined && { tabsGeneration: generation }),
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

  it.each(["at once", "after a reconnect that hasn't heard yet"])(
    "closes a new tab taken off the rail once the host says which it is, %s",
    (when) => {
      const { rail, requestId } = sentBeforeADrop();
      act(() => rail().cancelOpening(rail().opening[0].key));
      if (when !== "at once") {
        // The last connection may still be opening it: nothing is asked again.
        report(rail(), TABS, "t1", { firstOfConnection: true });
        expect(takeChromeBrowserNewTabs("conv_h")).toEqual([]);
      }

      report(rail(), [...TABS, blank("n1")], "t1", {
        requests: { opened: { [requestId]: "n1" }, failed: [] },
      });

      expect(takeChromeBrowserCloses("conv_h")).toEqual(["n1"]);
      expect(rail().tabs?.map((tab) => tab.id)).toEqual(["t1", "t2"]);
    },
  );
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

  it("closes its tab when a reconnect has none of the old tabs but answers it", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, [TABS[0]], "t1", { firstOfConnection: true });
    act(() => result.current.openTab());
    const [sent] = sendQueued(() => result.current);
    act(() => result.current.cancelOpening(result.current.opening[0].key));

    // Another window closed the old tab; the host opened this one before the drop.
    report(result.current, [blank("n1")], "n1", {
      firstOfConnection: true,
      requests: { opened: { [sent.requestId]: "n1" }, failed: [] },
    });

    expect(takeChromeBrowserCloses("conv_h")).toEqual(["n1"]);
    expect(result.current.tabs).toEqual([]);
  });

  it("closes a tab known only by its request after a reload only while blank", () => {
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(result.current, TABS, "t1", { firstOfConnection: true });
    act(() => result.current.openTab({ url: "https://example.net/a" }));
    const [sent] = sendQueued(() => result.current);
    act(() => result.current.cancelOpening(result.current.opening[0].key));
    resetChromeBrowserTabsForTests();
    const reloaded = renderHook(() => useChromeBrowserTab("conv_h")).result;

    // Its address wasn't kept, so a page there can't be told from one the user went to.
    report(
      reloaded.current,
      [...TABS, { id: "n1", title: "A", url: "https://example.net/a" }],
      "t1",
      {
        firstOfConnection: true,
        requests: { opened: { [sent.requestId]: "n1" }, failed: [] },
      },
    );

    expect(takeChromeBrowserCloses("conv_h")).toEqual([]);
    expect(reloaded.current.tabs?.map((tab) => tab.id)).toEqual(["t1", "t2", "n1"]);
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
    hostDropsTheTabs();
    report(result.current, [blank("b0")], "b0", { firstOfConnection: true });
    const sent = sendQueued(() => result.current);
    expect(sent.map((tab) => tab.url)).toEqual([same.url, same.url]);
    return { rail: () => result.current, sent };
  }

  it.each(["drop", "reload"])(
    "reopens each of two remembered tabs at one address once, when one opened before a %s",
    (how) => {
      const { rail, sent } = twoRememberedAtOneAddress();
      let current = rail;
      if (how === "reload") {
        resetChromeBrowserTabsForTests();
        const reloaded = renderHook(() => useChromeBrowserTab("conv_h")).result;
        current = () => reloaded.current;
      }

      report(current(), [blank("b0"), { id: "n1", ...same }], "n1", {
        firstOfConnection: true,
        requests: { opened: { [sent[0].requestId]: "n1" }, failed: [] },
      });

      // Only the other is asked for, by its own request again.
      expect(takeChromeBrowserNewTabs("conv_h")).toEqual([sent[1]]);
    },
  );

  it("reopens each remembered page once for two windows of the session after a Stop", () => {
    // Both windows remember the tabs from before the Stop.
    const { result: first } = renderHook(() => useChromeBrowserTab("conv_h"));
    hostDropsTheTabs();
    report(first.current, [blank("b0")], "b0", { firstOfConnection: true });
    const sent = sendQueued(() => first.current);
    expect(sent.map((tab) => tab.url)).toEqual(TABS.map((tab) => tab.url));

    // The other window has its own memory and storage, still from before the Stop.
    resetChromeBrowserTabsForTests();
    localStorage.clear();
    writeSessionWorkspaceState("conv_h", {
      chromeBrowserOpen: true,
      chromeBrowserTabs: TABS,
      chromeBrowserTabsGeneration: "g1",
    });
    const { result: second } = renderHook(() => useChromeBrowserTab("conv_h"));
    const opened = { [sent[0].requestId]: "n1", [sent[1].requestId]: "n2" };
    report(
      second.current,
      [blank("b0"), { ...TABS[0], id: "n1" }, { ...TABS[1], id: "n2" }],
      "n1",
      {
        firstOfConnection: true,
        requests: { opened, failed: [] },
      },
    );

    // It asks for the same pages by the same requests, which the host has answered.
    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([]);
    expect(second.current.opening).toEqual([]);
    expect(second.current.tabs?.map((tab) => tab.id)).toEqual(["n1", "n2"]);
  });

  it("reopens no page another window of the session closed while this one was away", () => {
    const { result: away } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(away.current, TABS, "t1", { firstOfConnection: true });
    // While this window's pane is hidden, another window, with its own memory, closes every
    // tab; the host keeps a blank one in their place.
    resetChromeBrowserTabsForTests();
    const { result: other } = renderHook(() => useChromeBrowserTab("conv_h"));
    report(other.current, TABS, "t1", { firstOfConnection: true });
    act(() => other.current.close("t1", { whileShown: true }));
    act(() => other.current.close("t2"));
    expect(takeChromeBrowserCloses("conv_h")).toEqual(["t1", "t2"]);

    // This window's pane is shown again, on the same generation of the session's tabs.
    report(away.current, [blank("b0")], "b0", { firstOfConnection: true });

    expect(takeChromeBrowserNewTabs("conv_h")).toEqual([]);
    expect(away.current.opening).toEqual([]);
    expect(away.current.tabs?.map((tab) => tab.id)).toEqual(["b0"]);
  });

  it("reopens the remembered pages when the host has none of them and can't name their generation", () => {
    // The host couldn't record a generation, as with its request file locked.
    generation = undefined;
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));

    report(result.current, [blank("b0")], "b0", { firstOfConnection: true });

    expect(sendQueued(() => result.current).map((tab) => tab.url)).toEqual(
      TABS.map((tab) => tab.url),
    );
  });

  it("asks again for a refused page by the next request every window would use", () => {
    writeSessionWorkspaceState("conv_h", { chromeBrowserOpen: true, chromeBrowserTabs: [TABS[0]] });
    const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
    hostDropsTheTabs();
    report(result.current, [blank("b0")], "b0", { firstOfConnection: true });
    const [first] = sendQueued(() => result.current);
    const failed = { opened: {}, failed: [first.requestId] };
    report(result.current, [blank("b0")], "b0", { requests: failed });

    report(result.current, [blank("b0")], "b0", { firstOfConnection: true, requests: failed });

    const [retry] = sendQueued(() => result.current);
    expect([first.requestId, retry.requestId]).toEqual(["restore-t1-0", "restore-t1-1"]);
  });

  it.each(["reconnect", "reload"])(
    "does not close a former replacement blank after the user navigates it (%s)",
    (how) => {
      writeSessionWorkspaceState("conv_h", {
        chromeBrowserOpen: true,
        chromeBrowserTabs: [TABS[0]],
      });
      const { result } = renderHook(() => useChromeBrowserTab("conv_h"));
      hostDropsTheTabs();
      report(result.current, [blank("b0")], "b0", { firstOfConnection: true });
      const [first] = sendQueued(() => result.current);
      // Reopening Home fails, and the user goes somewhere in the host's blank tab.
      const failed = { opened: {}, failed: [first.requestId] };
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
        requests: { opened: { [retry.requestId]: "n1" }, failed: failed.failed },
      });

      expect(takeChromeBrowserCloses("conv_h")).toEqual([]);
      expect(rail().tabs?.map((tab) => tab.id)).toEqual(["b0", "n1"]);
      expect(readSessionWorkspaceState("conv_h").replacingChromeBrowserTabs).toEqual([]);
    },
  );
});
