import { afterEach, describe, expect, it, vi } from "vitest";

import {
  MAX_SAVED_SESSIONS,
  parsePlace,
  readWorkspaceTabsSession,
  saveWorkspaceTabsSession,
  WORKSPACE_TABS_STORAGE_KEY,
  type WorkspaceTabsSessionState,
} from "./workspaceTabsPersistence";
import type { WorkspacePlace } from "./workspacePlace";
import type { WorkspaceTab } from "./workspaceTab";

const state: WorkspaceTabsSessionState = {
  tabs: [
    { id: "f", place: { kind: "files" }, role: "files", openedBy: "restore" },
    {
      id: "a",
      place: { kind: "files", path: "a.ts", line: { start: 3, end: 9 } },
      openedBy: "user",
    },
    {
      id: "w",
      place: { kind: "web", url: "https://example.com/" },
      binding: { kind: "browser-view", viewKey: "v1" },
      openedBy: "user",
    },
    {
      id: "p",
      place: { kind: "pull", url: "https://github.com/o/r/pull/1", view: "changes" },
      openedBy: "user",
    },
    {
      id: "q",
      place: { kind: "pull", url: "https://github.com/o/r/pull/2", view: "changes", list: true },
      openedBy: "user",
    },
    { id: "k", place: { kind: "tasks" }, openedBy: "user" },
    // A list the person asked for stays the list after a reload, even with one PR.
    { id: "l", place: { kind: "pulls", chosen: true }, openedBy: "user" },
    {
      id: "s",
      place: { kind: "space", id: "board" },
      binding: { kind: "space", id: "board" },
      openedBy: "restore",
    },
    { id: "n", place: { kind: "space" }, binding: { kind: "space" }, openedBy: "user" },
  ],
  selectedTabId: "a",
  timeline: [
    { tabId: "f", place: { kind: "files" } },
    { tabId: "a", place: { kind: "files", path: "a.ts", line: { start: 3, end: 9 } } },
  ],
  cursor: 1,
  closed: [{ tab: { id: "c", place: { kind: "pulls" }, openedBy: "user" }, index: 1 }],
};

afterEach(() => {
  window.localStorage.clear();
  vi.restoreAllMocks();
});

describe("workspace tab storage", () => {
  describe("Chrome tabs", () => {
    const chromeTab = (id: string, place: WorkspacePlace): WorkspaceTab => ({
      id,
      place,
      binding: { kind: "chrome" },
      openedBy: "user",
    });
    const host = chromeTab("h", { kind: "chrome", tab: "host-1" });
    const single = chromeTab("s", { kind: "chrome" });
    const opening = chromeTab("o", { kind: "chrome", opening: "o1" });

    it("saves host tabs and the single tab, and leaves openings out with their visits", () => {
      const saved: WorkspaceTabsSessionState = {
        tabs: [host, single, opening],
        selectedTabId: "o",
        timeline: [
          { tabId: "h", place: host.place },
          { tabId: "s", place: single.place },
          { tabId: "o", place: opening.place },
        ],
        cursor: 2,
        closed: [
          { tab: opening, index: 0 },
          { tab: host, index: 1, chromeUrl: "https://example.com/page" },
        ],
      };
      expect(saveWorkspaceTabsSession("c1", saved)).toBe("saved");
      expect(window.localStorage.getItem(WORKSPACE_TABS_STORAGE_KEY)).not.toContain("o1");
      expect(readWorkspaceTabsSession("c1")).toEqual({
        status: "saved",
        state: {
          tabs: [host, single],
          // The tab Back from the opening shows.
          selectedTabId: "s",
          timeline: [
            { tabId: "h", place: host.place },
            { tabId: "s", place: single.place },
          ],
          cursor: 1,
          closed: [{ tab: host, index: 1, chromeUrl: "https://example.com/page" }],
        },
      });
    });

    it("saves the next visit in place of an opening with none before it", () => {
      saveWorkspaceTabsSession("c4", {
        tabs: [host, opening],
        selectedTabId: "o",
        timeline: [
          { tabId: "o", place: opening.place },
          { tabId: "h", place: host.place },
        ],
        cursor: 0,
        closed: [],
      });
      expect(readWorkspaceTabsSession("c4")).toEqual({
        status: "saved",
        state: {
          tabs: [host],
          selectedTabId: "h",
          timeline: [{ tabId: "h", place: host.place }],
          cursor: 0,
          closed: [],
        },
      });
    });

    it("keeps a closed entry's address only when it is safe to save", () => {
      const closed = [
        { tab: host, index: 0, chromeUrl: "https://example.com/?token=private" },
        { tab: host, index: 1, chromeUrl: "javascript:alert(1)" },
        { tab: { ...host, id: "g", binding: undefined, place: { kind: "files" } }, index: 2 },
      ] as WorkspaceTabsSessionState["closed"];
      saveWorkspaceTabsSession("c2", { ...state, closed });
      const read = readWorkspaceTabsSession("c2");
      expect(read).toMatchObject({ status: "saved" });
      expect(JSON.stringify(read)).not.toContain("chromeUrl");
      expect(window.localStorage.getItem(WORKSPACE_TABS_STORAGE_KEY)).not.toContain("private");

      // An address saved unchecked, as by an older build, is dropped as it's read.
      saveWorkspaceTabsSession("c3", {
        ...state,
        closed: [{ tab: host, index: 0, chromeUrl: "https://example.com/safe" }],
      });
      const tampered = window.localStorage
        .getItem(WORKSPACE_TABS_STORAGE_KEY)!
        .replace("https://example.com/safe", "javascript:alert(1)");
      expect(tampered).toContain("javascript:alert(1)");
      window.localStorage.setItem(WORKSPACE_TABS_STORAGE_KEY, tampered);
      const reread = readWorkspaceTabsSession("c3");
      expect(reread).toMatchObject({ status: "saved" });
      expect(JSON.stringify(reread)).not.toContain("chromeUrl");
    });
  });

  it("restores what it saved", () => {
    expect(saveWorkspaceTabsSession("s1", state)).toBe("saved");
    expect(readWorkspaceTabsSession("s1")).toEqual({ status: "saved", state });
    expect(readWorkspaceTabsSession("s2")).toEqual({ status: "missing" });
  });

  it("restores a Changes visit's compared folder in tabs, history and closed tabs", () => {
    const rooted = {
      kind: "changes",
      comparison: { kind: "saved", intent: "head" },
      comparisonRoot: "/repo/.worktrees/feature",
    } as const;
    const withRoots: WorkspaceTabsSessionState = {
      ...state,
      tabs: [...state.tabs, { id: "d", place: rooted, openedBy: "user" }],
      timeline: [...state.timeline, { tabId: "d", place: rooted }],
      cursor: 2,
      closed: [{ tab: { id: "e", place: rooted, openedBy: "user" }, index: 0 }],
    };
    expect(saveWorkspaceTabsSession("s1", withRoots)).toBe("saved");
    expect(readWorkspaceTabsSession("s1")).toEqual({ status: "saved", state: withRoots });
  });

  it("restores every Files tab as a Files tab", () => {
    const second = { id: "f2", place: { kind: "files", path: "b.ts" }, role: "files" } as const;
    const withTwo: WorkspaceTabsSessionState = {
      ...state,
      tabs: [...state.tabs, { ...second, openedBy: "user" }],
    };
    expect(saveWorkspaceTabsSession("s1", withTwo)).toBe("saved");
    const restored = readWorkspaceTabsSession("s1");
    expect(restored.status).toBe("saved");
    const tabs = restored.status === "saved" ? restored.state.tabs : [];
    expect(tabs.filter((tab) => "role" in tab && tab.role === "files")).toHaveLength(2);
  });

  it("restores the Workspace settings a strip took, and drops a malformed record", () => {
    const tabSettings = { pinned: ["files" as const, "tasks" as const], initial: "tasks" as const };
    expect(saveWorkspaceTabsSession("s1", { ...state, tabSettings })).toBe("saved");
    expect(readWorkspaceTabsSession("s1")).toEqual({
      status: "saved",
      state: { ...state, tabSettings },
    });
    expect(
      saveWorkspaceTabsSession("s2", {
        ...state,
        tabSettings: { pinned: "files", initial: null } as never,
      }),
    ).toBe("saved");
    expect(readWorkspaceTabsSession("s2")).toEqual({ status: "saved", state });
  });

  it("never overwrites a store a newer version wrote, and reads nothing from it", () => {
    const newer = JSON.stringify({ version: 2, sessions: [{ id: "s1", tabs: [] }] });
    window.localStorage.setItem(WORKSPACE_TABS_STORAGE_KEY, newer);
    expect(readWorkspaceTabsSession("s1")).toEqual({ status: "read-only" });
    expect(saveWorkspaceTabsSession("s1", state)).toBe("read-only");
    expect(window.localStorage.getItem(WORKSPACE_TABS_STORAGE_KEY)).toBe(newer);
  });

  it("keeps a tab of an unknown kind exactly as it was, across a save", () => {
    const future = { id: "x", place: { kind: "issue", id: "I-1" }, openedBy: "agent" };
    window.localStorage.setItem(
      WORKSPACE_TABS_STORAGE_KEY,
      JSON.stringify({
        version: 1,
        sessions: [{ id: "s1", ...state, tabs: [...state.tabs, future] }],
      }),
    );
    const read = readWorkspaceTabsSession("s1");
    expect(read.status === "saved" && read.state.tabs.at(-1)).toEqual({ id: "x", unknown: future });
    if (read.status === "saved") saveWorkspaceTabsSession("s1", read.state);
    const raw = JSON.parse(window.localStorage.getItem(WORKSPACE_TABS_STORAGE_KEY)!);
    expect(raw.sessions[0].tabs.at(-1)).toEqual(future);
  });

  it("loads a Diffs tab saved before file tabs existed as it was, and keeps a file tab", () => {
    const fileTab = { kind: "changes", path: "b.go", fileTab: true } as const;
    const saved = {
      ...state,
      tabs: [
        { id: "d", place: { kind: "changes", path: "a.go" }, openedBy: "user" },
        { id: "b", place: fileTab, openedBy: "user" },
        { id: "x", place: { kind: "changes", fileTab: true }, openedBy: "user" },
      ],
      selectedTabId: "d",
      timeline: [],
      cursor: -1,
      closed: [],
    };
    window.localStorage.setItem(
      WORKSPACE_TABS_STORAGE_KEY,
      JSON.stringify({ version: 1, sessions: [{ id: "s1", ...saved }] }),
    );
    const read = readWorkspaceTabsSession("s1");
    expect(
      read.status === "saved" && read.state.tabs.map((tab) => "place" in tab && tab.place),
    ).toEqual([{ kind: "changes", path: "a.go" }, fileTab, { kind: "changes" }]);
  });

  it("keeps a Changes visit's comparison, and drops one this app can't read", () => {
    const typed = { kind: "typed", base: "v1", head: "" } as const;
    expect(parsePlace({ kind: "changes", comparison: typed })).toEqual({
      kind: "changes",
      comparison: typed,
    });
    expect(parsePlace({ kind: "changes", comparison: { kind: "saved", intent: "head" } })).toEqual({
      kind: "changes",
      comparison: { kind: "saved", intent: "head" },
    });
    expect(
      parsePlace({ kind: "changes", comparison: { kind: "saved", intent: "sideways" } }),
    ).toEqual({ kind: "changes" });
    expect(parsePlace({ kind: "changes", comparison: { kind: "typed", base: "" } })).toEqual({
      kind: "changes",
    });
  });

  it("keeps the folder a Changes visit compared, only with its comparison and absolute", () => {
    const head = { kind: "saved", intent: "head" } as const;
    const root = "/repo/.worktrees/feature";
    expect(parsePlace({ kind: "changes", comparison: head, comparisonRoot: root })).toEqual({
      kind: "changes",
      comparison: head,
      comparisonRoot: root,
    });
    expect(parsePlace({ kind: "changes", comparisonRoot: root })).toEqual({ kind: "changes" });
    // A malformed folder goes alone, and a saved spelling reads as its link would.
    for (const malformed of ["wt", "/repo\0/wt", "/../wt"]) {
      expect(parsePlace({ kind: "changes", comparison: head, comparisonRoot: malformed })).toEqual({
        kind: "changes",
        comparison: head,
      });
    }
    expect(
      parsePlace({
        kind: "changes",
        comparison: head,
        comparisonRoot: "/repo/./x/../.worktrees/feature/",
      }),
    ).toEqual({ kind: "changes", comparison: head, comparisonRoot: root });
  });

  it.each([false, "true", 1, null, {}])(
    "restores a pull request without list mode for list: %j",
    (list) => {
      expect(
        parsePlace({ kind: "pull", url: "https://github.com/o/r/pull/1", view: "changes", list }),
      ).toEqual({ kind: "pull", url: "https://github.com/o/r/pull/1", view: "changes" });
    },
  );

  it("drops malformed fields one by one and keeps the rest", () => {
    window.localStorage.setItem(
      WORKSPACE_TABS_STORAGE_KEY,
      JSON.stringify({
        version: 1,
        sessions: [
          {
            id: "s1",
            tabs: [
              {
                id: "a",
                place: { kind: "files", path: "a.ts", line: { start: 0 } },
                openedBy: "nobody",
              },
              { id: "", place: { kind: "files" } },
              { id: "t", place: { kind: "terminal" } },
              { id: "a", place: { kind: "pulls" } },
            ],
            selectedTabId: "missing",
            timeline: [{ tabId: "gone", place: { kind: "files" } }, "junk"],
            cursor: "x",
            closed: [{ index: "x" }],
          },
        ],
      }),
    );
    expect(readWorkspaceTabsSession("s1")).toEqual({
      status: "saved",
      state: {
        tabs: [{ id: "a", place: { kind: "files", path: "a.ts" }, openedBy: "restore" }],
        selectedTabId: null,
        timeline: [],
        cursor: -1,
        closed: [],
      },
    });
  });

  it("keeps the history cursor on its own visit when an earlier visit is dropped", () => {
    window.localStorage.setItem(
      WORKSPACE_TABS_STORAGE_KEY,
      JSON.stringify({
        version: 1,
        sessions: [
          {
            ...state,
            id: "s1",
            // The first visit's tab is gone; the cursor is on the Files visit after it.
            timeline: [
              { tabId: "gone", place: { kind: "files" } },
              { tabId: "f", place: { kind: "files" } },
              { tabId: "k", place: { kind: "tasks" } },
            ],
            cursor: 1,
          },
        ],
      }),
    );
    const read = readWorkspaceTabsSession("s1");
    if (read.status !== "saved") throw new Error(read.status);
    expect(read.state.timeline.map((visit) => visit.tabId)).toEqual(["f", "k"]);
    expect(read.state.timeline[read.state.cursor]?.tabId).toBe("f");
  });

  it("drops a space tab that isn't bound to its own space", () => {
    const saved = (tab: Record<string, unknown>) =>
      window.localStorage.setItem(
        WORKSPACE_TABS_STORAGE_KEY,
        JSON.stringify({
          version: 1,
          sessions: [
            {
              id: "s1",
              tabs: [{ id: "f", place: { kind: "files" }, role: "files", openedBy: "user" }, tab],
              selectedTabId: "f",
              timeline: [],
              cursor: -1,
              closed: [],
            },
          ],
        }),
      );
    const tabIds = () => {
      const read = readWorkspaceTabsSession("s1");
      return read.status === "saved" ? read.state.tabs.map((tab) => tab.id) : [];
    };
    saved({ id: "x", place: { kind: "space", id: "board" }, openedBy: "user" });
    expect(tabIds()).toEqual(["f"]);
    saved({
      id: "x",
      place: { kind: "space", id: "board" },
      binding: { kind: "space", id: "other" },
      openedBy: "user",
    });
    expect(tabIds()).toEqual(["f"]);
    saved({ id: "x", place: { kind: "files" }, binding: { kind: "space" }, openedBy: "user" });
    expect(tabIds()).toEqual(["f"]);
  });

  it("keeps the most recently saved sessions", () => {
    for (let index = 0; index <= MAX_SAVED_SESSIONS; index += 1) {
      saveWorkspaceTabsSession(`s${index}`, state);
    }
    expect(readWorkspaceTabsSession("s0")).toEqual({ status: "missing" });
    expect(readWorkspaceTabsSession(`s${MAX_SAVED_SESSIONS}`).status).toBe("saved");
  });

  it("reports a refused write", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    expect(saveWorkspaceTabsSession("s1", state)).toBe("failed");
  });
});
