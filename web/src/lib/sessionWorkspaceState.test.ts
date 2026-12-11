import { afterEach, describe, expect, it, vi } from "vitest";
import {
  type SessionWorkspaceState,
  readSessionWorkspaceState,
  resetSessionWorkspaceTabSelections,
  saveSessionWorkspaceState,
  unpinSessionWorkspaceTabs,
  writeSessionWorkspaceState,
} from "./sessionWorkspaceState";

const STORAGE_KEY = "omnigent:session-workspace-state";
// Mirrors MAX_SESSIONS in the source; the pruning tests below seed exactly this
// many sessions to sit right at the cap.
const MAX_SESSIONS = 100;

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("sessionWorkspaceState", () => {
  it("returns an empty object for an unknown session", () => {
    // No stored entry must read as a clean "fresh session" state, not an error.
    expect(readSessionWorkspaceState("conv_unknown")).toEqual({});
  });

  it("merges partial patches into one session rather than replacing", () => {
    writeSessionWorkspaceState("conv_a", { open: true, widthPx: 480 });
    writeSessionWorkspaceState("conv_a", { rightRailTab: "subagents" });

    // The second write patches only rightRailTab; open/widthPx from the first
    // write must survive. A failure here means writes clobber the whole entry
    // instead of merging.
    expect(readSessionWorkspaceState("conv_a")).toEqual({
      open: true,
      widthPx: 480,
      rightRailTab: "subagents",
    });
  });

  it("remembers a selected space tab", () => {
    writeSessionWorkspaceState("conv_space", {
      rightRailTab: "space",
      selectedSpaceKey: "space:board",
    });
    expect(readSessionWorkspaceState("conv_space")).toEqual({
      rightRailTab: "space",
      selectedSpaceKey: "space:board",
    });
    resetSessionWorkspaceTabSelections();
    expect(readSessionWorkspaceState("conv_space")).toEqual({});
  });

  it("remembers the Chrome tabs the host listed, dropping malformed entries", () => {
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([
        {
          id: "conv_chrome",
          state: {
            chromeBrowserOpen: true,
            chromeBrowserTabs: [
              { id: "t1", title: "Docs", url: "https://example.com/" },
              { id: "t1", title: "Duplicate", url: "https://example.com/again" },
              { id: "", title: "No id" },
              { id: "t2", title: 7 },
              "not a tab",
            ],
            shownChromeBrowserTab: "t2",
            closingChromeBrowserTabs: ["t3", 4, "t3"],
          },
        },
      ]),
    );

    expect(readSessionWorkspaceState("conv_chrome")).toEqual({
      chromeBrowserOpen: true,
      chromeBrowserTabs: [
        { id: "t1", title: "Docs", url: "https://example.com/" },
        { id: "t2", title: "", url: "" },
      ],
      shownChromeBrowserTab: "t2",
      closingChromeBrowserTabs: ["t3"],
    });
  });

  it("keeps a bounded list of well-formed cancelled Chrome tab requests", () => {
    writeSessionWorkspaceState("conv_chrome_cancelled", {
      cancelledChromeBrowserRequests: [
        "r1",
        "not an id!",
        "r1",
        ...Array.from({ length: 30 }, (_, index) => `x${index}`),
      ],
    });

    const kept = readSessionWorkspaceState("conv_chrome_cancelled").cancelledChromeBrowserRequests;
    // The most recent ones, without repeats or ids no host takes.
    expect(kept).toHaveLength(20);
    expect(kept?.at(-1)).toBe("x29");
    expect(kept).not.toContain("not an id!");
  });

  it("keeps the request of a Chrome page being reopened, and only a well-formed one", () => {
    writeSessionWorkspaceState("conv_chrome_requests", {
      chromeBrowserTabs: [
        { id: "t1", title: "Docs", url: "https://example.com/", requestId: "r1" } as never,
      ],
      restoringChromeBrowserTabs: [
        { id: "t1", title: "Docs", url: "https://example.com/", requestId: "r1" },
        { id: "t2", title: "Guide", url: "https://example.org/", requestId: "not an id!" },
      ],
    });

    const state = readSessionWorkspaceState("conv_chrome_requests");
    expect(state.restoringChromeBrowserTabs).toEqual([
      { id: "t1", title: "Docs", url: "https://example.com/", requestId: "r1" },
      { id: "t2", title: "Guide", url: "https://example.org/" },
    ]);
    // The host's own list carries none.
    expect(state.chromeBrowserTabs).toEqual([
      { id: "t1", title: "Docs", url: "https://example.com/" },
    ]);
  });

  it.each(["chromeBrowserTabs", "restoringChromeBrowserTabs"] as const)(
    "keeps no Chrome tab address that may carry a credential in %s, on write as on read",
    (field) => {
      writeSessionWorkspaceState("conv_chrome_write", {
        [field]: [
          { id: "t1", title: "Docs", url: "https://example.com/docs" },
          { id: "t2", title: "Signed in", url: "https://example.com/callback?access_token=x" },
          { id: "t3", title: "Session", url: "https://example.com/app;jsessionid=abc" },
          {
            id: "t5",
            title: "https://example.com/callback?code=synthetic",
            url: "https://example.com/callback?code=synthetic",
          },
          { id: "t6", title: "https://example.org/plain", url: "https://example.org/plain" },
          // An ordinary title with a colon, and a credential-bearing address as the title of a
          // page whose own address is kept.
          { id: "t8", title: "Re: meeting notes", url: "https://example.org/mail" },
          { id: "t9", title: "example.com/cb?access_token=x", url: "https://example.org/safe" },
          // A scheme-less address as the title of a page whose address isn't kept.
          {
            id: "t7",
            title: "example.com/cb?access_token=x",
            url: "https://example.com/cb?access_token=x",
          },
          { id: "t4", title: "about:blank", url: "about:blank" },
          // A web address with spaces, as Chrome shows a query's, is checked all the same.
          {
            id: "t10",
            title: "https://example.com/cb?q=a b&access_token=x",
            url: "https://example.org/safe",
          },
          ...Array.from({ length: 120 }, (_, index) => ({
            id: `extra-${index}`,
            title: "",
            url: "https://example.org/",
          })),
        ],
      });

      const tabs = readSessionWorkspaceState("conv_chrome_write")[field] ?? [];
      const saved = (id: string) => {
        const tab = tabs.find((each) => each.id === id);
        return tab && [tab.title, tab.url];
      };
      expect(["t1", "t2", "t3", "t5", "t6", "t7", "t4"].map(saved)).toEqual([
        ["Docs", "https://example.com/docs"],
        ["", ""],
        ["", ""],
        // Chrome titles an untitled page with its address; such a title is kept only if safe.
        ["", ""],
        ["https://example.org/plain", "https://example.org/plain"],
        ["", ""],
        ["", ""],
      ]);
      expect(saved("t8")).toEqual(["Re: meeting notes", "https://example.org/mail"]);
      expect(saved("t9")).toEqual(["", "https://example.org/safe"]);
      expect(saved("t10")).toEqual(["", "https://example.org/safe"]);
      expect(tabs).toHaveLength(100);
      const stored = localStorage.getItem(STORAGE_KEY) ?? "";
      // An unsafe address already in storage is dropped on read too.
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify([
          {
            id: "conv_chrome_seeded",
            state: {
              [field]: [
                { id: "s1", title: "Callback", url: "https://example.com/cb?access_token=x" },
              ],
            },
          },
        ]),
      );
      expect(readSessionWorkspaceState("conv_chrome_seeded")[field]).toEqual([
        { id: "s1", title: "", url: "" },
      ]);
      expect(stored).not.toContain("access_token");
      expect(stored).not.toContain("jsessionid");
      expect(stored).not.toContain("code=synthetic");
    },
  );

  it("remembers a selected GitHub tab", () => {
    writeSessionWorkspaceState("conv_github", { rightRailTab: "github" });
    expect(readSessionWorkspaceState("conv_github").rightRailTab).toBe("github");
  });

  it("remembers opened built-in pages and an empty selection", () => {
    writeSessionWorkspaceState("conv_panels", {
      rightRailTab: null,
      openPanels: ["changes", "github"],
    });
    expect(readSessionWorkspaceState("conv_panels")).toEqual({
      rightRailTab: null,
      openPanels: ["changes", "github"],
    });

    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([
        {
          id: "conv_panels",
          state: { openPanels: ["changes", "browser", "sidechat", "changes", null, "bad"] },
        },
      ]),
    );
    expect(readSessionWorkspaceState("conv_panels").openPanels).toEqual(["changes"]);
  });

  it("preserves opened pages for a default change", () => {
    writeSessionWorkspaceState("conv_panels", { rightRailTab: "changes", openPanels: ["changes"] });
    resetSessionWorkspaceTabSelections();
    expect(readSessionWorkspaceState("conv_panels")).toEqual({ openPanels: ["changes"] });
  });

  it("forgets only newly unpinned pages while preserving other tabs and selections", () => {
    const fileState = {
      open: true,
      widthPx: 480,
      openFiles: ["README.md"],
      selectedFilePath: "README.md",
    };
    writeSessionWorkspaceState("conv_files", {
      ...fileState,
      rightRailTab: "changes",
      openPanels: ["changes", "github"],
    });
    const otherSessions = {
      shell: {
        rightRailTab: "github",
        openPanels: ["github"],
        selectedTerminalKey: "terminal:one",
      },
      browser: {
        rightRailTab: "browser",
        openBrowsers: ["browser:one"],
        selectedBrowserId: "browser:one",
      },
      sidechat: { rightRailTab: "sidechat", openSideChats: ["child"], selectedSideChatId: "child" },
    } satisfies Record<string, SessionWorkspaceState>;
    for (const [id, state] of Object.entries(otherSessions)) writeSessionWorkspaceState(id, state);

    unpinSessionWorkspaceTabs(["changes"]);

    expect(readSessionWorkspaceState("conv_files")).toEqual({
      ...fileState,
      openPanels: ["github"],
    });
    for (const [id, state] of Object.entries(otherSessions))
      expect(readSessionWorkspaceState(id)).toEqual(state);
  });

  it("keeps sessions isolated by id", () => {
    writeSessionWorkspaceState("conv_a", { open: true });
    writeSessionWorkspaceState("conv_b", { open: false, widthPx: 600 });

    // Writing conv_b must not bleed into conv_a — a failure means the store is
    // keying entries together or sharing state across ids.
    expect(readSessionWorkspaceState("conv_a")).toEqual({ open: true });
    expect(readSessionWorkspaceState("conv_b")).toEqual({ open: false, widthPx: 600 });
  });

  it("caps the persisted open-file tabs at 20, keeping the most recent", () => {
    // Persist 25 file tabs in open order ("f0".."f24").
    const files = Array.from({ length: 25 }, (_, i) => `f${i}`);
    writeSessionWorkspaceState("conv_files", { openFiles: files });

    // Only the most-recent 20 (f5..f24) survive; the 5 oldest are dropped.
    // Failure means the cap didn't apply (unbounded growth) or trimmed the
    // wrong end (kept the stale tabs instead of the recent ones).
    const stored = readSessionWorkspaceState("conv_files").openFiles;
    expect(stored).toEqual(Array.from({ length: 20 }, (_, i) => `f${i + 5}`));
  });

  it("persists shell tabs (openTerminals + selectedTerminalKey) per session", () => {
    writeSessionWorkspaceState("conv_shell", {
      openTerminals: ["terminal:a", "terminal:b"],
      selectedTerminalKey: "terminal:b",
    });

    // Shell tabs round-trip like file tabs so a session switch / reload can
    // restore the strip. A failure means the fields aren't persisted or the
    // sanitizer drops them.
    expect(readSessionWorkspaceState("conv_shell")).toEqual({
      openTerminals: ["terminal:a", "terminal:b"],
      selectedTerminalKey: "terminal:b",
    });
  });

  it("caps the persisted shell tabs at 20, keeping the most recent", () => {
    const terminals = Array.from({ length: 25 }, (_, i) => `terminal:t${i}`);
    writeSessionWorkspaceState("conv_terms", { openTerminals: terminals });

    const stored = readSessionWorkspaceState("conv_terms").openTerminals;
    expect(stored).toEqual(Array.from({ length: 20 }, (_, i) => `terminal:t${i + 5}`));
  });

  it("caps the persisted browser tabs at 20, keeping the most recent", () => {
    const browsers = Array.from({ length: 25 }, (_, i) => `browser:b${i}`);
    writeSessionWorkspaceState("conv_browsers", { openBrowsers: browsers });

    const stored = readSessionWorkspaceState("conv_browsers").openBrowsers;
    expect(stored).toEqual(Array.from({ length: 20 }, (_, i) => `browser:b${i + 5}`));
  });

  it("caps the persisted sub-agent tabs at 20, keeping the most recent", () => {
    const tabs = Array.from({ length: 25 }, (_, i) => `subagent:conv_${i}`);
    writeSessionWorkspaceState("conv_parent", { openSubagentTabs: tabs });

    expect(readSessionWorkspaceState("conv_parent").openSubagentTabs).toEqual(tabs.slice(5));
  });

  it("reports whether storage accepted a save", () => {
    expect(saveSessionWorkspaceState("conv_a", { open: true })).toBe(true);

    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    expect(saveSessionWorkspaceState("conv_a", { open: false })).toBe(false);
    expect(() => writeSessionWorkspaceState("conv_a", { open: false })).not.toThrow();
    expect(readSessionWorkspaceState("conv_a")).toEqual({ open: true });
  });

  it("discards saved pages when they prevent workspace settings from persisting", () => {
    for (const id of ["conv_a", "conv_b"]) {
      writeSessionWorkspaceState(id, {
        open: true,
        openBrowsers: ["tab"],
        browserPages: { tab: { url: "https://docs.example/", owner: "user-a" } },
      });
    }
    // Chrome tab lists are page metadata too.
    const chromePage = { id: "c1", title: "Docs", url: "https://docs.example/" };
    writeSessionWorkspaceState("conv_c", {
      open: true,
      chromeBrowserTabs: [chromePage],
      restoringChromeBrowserTabs: [chromePage],
    });
    const setItem = Storage.prototype.setItem;
    // Simulate a quota that fits the workspace settings, but not the page metadata.
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (value.length > 200) throw new DOMException("Quota exceeded", "QuotaExceededError");
      setItem.call(this, key, value);
    });

    expect(saveSessionWorkspaceState("conv_a", { widthPx: 480 })).toBe(true);
    expect(readSessionWorkspaceState("conv_a")).toEqual({
      open: true,
      openBrowsers: ["tab"],
      widthPx: 480,
    });
    expect(readSessionWorkspaceState("conv_b")).toEqual({ open: true, openBrowsers: ["tab"] });
    expect(readSessionWorkspaceState("conv_c")).toEqual({ open: true });
  });

  it("discards saved Chrome tabs alone when they prevent workspace settings from persisting", () => {
    const chromePage = { id: "c1", title: "Docs", url: "https://docs.example/" };
    writeSessionWorkspaceState("conv_c", {
      open: true,
      chromeBrowserTabs: [chromePage],
      restoringChromeBrowserTabs: [chromePage],
    });
    const setItem = Storage.prototype.setItem;
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (value.length > 80) throw new DOMException("Quota exceeded", "QuotaExceededError");
      setItem.call(this, key, value);
    });

    expect(saveSessionWorkspaceState("conv_c", { widthPx: 480 })).toBe(true);
    expect(readSessionWorkspaceState("conv_c")).toEqual({ open: true, widthPx: 480 });
  });

  it.each(["QuotaExceededError", "SecurityError"])(
    "preserves stored pages when saving still fails with %s",
    (name) => {
      const chromePage = { id: "c1", title: "Docs", url: "https://docs.example/" };
      const state = {
        open: true,
        browserPages: { tab: { url: "https://docs.example/", owner: "user-a" } },
        chromeBrowserTabs: [chromePage],
        restoringChromeBrowserTabs: [chromePage],
      };
      writeSessionWorkspaceState("conv_a", state);
      vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new DOMException("Storage unavailable", name);
      });

      expect(saveSessionWorkspaceState("conv_a", { open: false })).toBe(false);
      expect(readSessionWorkspaceState("conv_a")).toEqual(state);
    },
  );

  it("prunes the least-recently-touched session past the cap (numeric ids)", () => {
    // Seed exactly MAX_SESSIONS sessions with purely numeric ids ("1".."100").
    // Numeric-string keys are the case a plain object store gets wrong: V8
    // reorders integer-like keys into ascending numeric order, so the "touch =
    // move to most-recent" refresh and oldest-first pruning would both operate
    // on numeric order instead of recency.
    for (let i = 1; i <= MAX_SESSIONS; i++) {
      writeSessionWorkspaceState(String(i), { open: true });
    }

    // Re-touch the oldest session ("1"), making it the most-recently-touched.
    // In recency order the new oldest is now "2".
    writeSessionWorkspaceState("1", { rightRailTab: "files" });

    // One more session ("101") pushes the count to MAX_SESSIONS + 1, forcing a
    // single eviction of the least-recently-touched entry.
    writeSessionWorkspaceState("101", { open: true });

    // "1" must survive because it was just refreshed. With the old object-keyed
    // store, numeric ordering would put "1" at the front and evict it here —
    // this assertion is the regression guard for that bug.
    expect(readSessionWorkspaceState("1")).toEqual({ open: true, rightRailTab: "files" });
    // "2" is now the least-recently-touched, so it is the one evicted.
    expect(readSessionWorkspaceState("2")).toEqual({});
    // The newest write is retained.
    expect(readSessionWorkspaceState("101")).toEqual({ open: true });
  });

  it("drops invalid fields and corrupt storage without throwing", () => {
    // A non-array payload (the pre-array on-disk shape, or any corruption) must
    // read as empty rather than crashing the panel on boot.
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ conv_a: { open: true } }));
    expect(readSessionWorkspaceState("conv_a")).toEqual({});

    // Malformed per-field values are dropped while valid siblings are kept,
    // proving one bad field can't poison the whole entry.
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([{ id: "conv_b", state: { open: true, widthPx: -5, rightRailTab: "bogus" } }]),
    );
    expect(readSessionWorkspaceState("conv_b")).toEqual({ open: true });

    // Tab id lists keep each non-empty string once, in order.
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify([
        {
          id: "conv_c",
          state: { openSubagentTabs: ["subagent:a", "", 7, "subagent:a", "subagent:b"] },
        },
      ]),
    );
    expect(readSessionWorkspaceState("conv_c")).toEqual({
      openSubagentTabs: ["subagent:a", "subagent:b"],
    });

    // Stored browser pages are validated again when read.
    localStorage.setItem(
      STORAGE_KEY,
      `[{"id":"conv_d","state":{"browserPages":{
        "tab-1":{"url":"https://docs.example/#/guide?section=2","title":7,"owner":"user-a"},
        "tab-2":{"url":"javascript:alert(1)","owner":"user-a"},
        "tab-3":"https://bare.example/",
        "tab-4":{"url":"https://unowned.example/"},
        "tab-5":{"url":"https://app.example/?PHPSESSID=synthetic","owner":"user-a"},
        "tab-6":{"url":"https://app.example/report;jsessionid=synthetic","owner":"user-a"},
        "tab-7":{"url":"https://app.example/#/callback;code=synthetic","owner":"user-a"},
        "tab-8":{"url":"https://app.example/?sid=synthetic","owner":"user-a"},
        "tab-9":{"url":"https://app.example/report;sid=synthetic","owner":"user-a"},
        "__proto__":{"url":"https://proto.example/","owner":"user-a"}
      }}}]`,
    );
    const pages = readSessionWorkspaceState("conv_d").browserPages;
    expect(Object.entries(pages ?? {})).toEqual([
      ["tab-1", { url: "https://docs.example/#/guide?section=2", owner: "user-a" }],
      ["__proto__", { url: "https://proto.example/", owner: "user-a" }],
    ]);
    expect(pages?.url).toBeUndefined();
  });
});
