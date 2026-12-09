import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type * as SharedDiffWorkersModule from "@/components/diff-review/sharedDiffWorkers";
import type * as UseTerminalsModule from "@/hooks/useTerminals";
import type * as HotkeysModule from "@/lib/hotkeys";
import type * as IdentityModule from "@/lib/identity";
import type { TerminalInfo } from "@/lib/terminals";
import {
  publishBrowserPageHistory,
  resetBrowserPageHistoryForTests,
} from "@/lib/browserPageHistory";
import { browserViewId } from "@/lib/browserTabs";
import { registeredPaletteCommands } from "@/test/paletteCommands";

import { WorkspaceTabsHost, type WorkspaceTabsHostProps } from "./WorkspaceTabsHost";
import type { WorkspaceTabsPanel } from "./WorkspaceTabsPanel";
import {
  openWorkspaceNewTab,
  resetWorkspaceTabsSessionsForTests,
  workspaceTabsSession,
} from "./workspaceTabsSessions";

const captured = vi.hoisted(() => ({
  panel: null as ComponentProps<typeof WorkspaceTabsPanel> | null,
  deleteTerminal: vi.fn(async (_id: string) => undefined),
  deleteOptions: undefined as { reportsFailure?: boolean } | undefined,
  warmDiffWorkers: vi.fn(),
}));
// Who asks for the diff highlighting workers to start ahead of a review.
vi.mock("@/components/diff-review/sharedDiffWorkers", async (importOriginal) => ({
  ...(await importOriginal<typeof SharedDiffWorkersModule>()),
  useWarmSharedDiffWorkers: () => captured.warmDiffWorkers(),
}));
vi.mock("./WorkspaceTabsPanel", () => ({
  WorkspaceTabsPanel: (props: ComponentProps<typeof WorkspaceTabsPanel>) => {
    captured.panel = props;
    return <div data-testid="tabs-panel" />;
  },
}));
// The Mac app's tab chords are the ones a page can hand over.
vi.mock("@/lib/hotkeys", async (importOriginal) => ({
  ...(await importOriginal<typeof HotkeysModule>()),
  isMacPlatform: () => true,
}));
// The runner's answer about a shell being closed; null fails the request, so the close asks.
const shellState = vi.hoisted(() => ({ body: null as Record<string, unknown> | null }));
vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    authenticatedFetch: async (input: RequestInfo | URL, init?: RequestInit) => {
      if (!String(input).endsWith("/shell")) return actual.authenticatedFetch(input, init);
      if (shellState.body === null) throw new TypeError("offline");
      return new Response(JSON.stringify(shellState.body), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  };
});
vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useDeleteTerminal: (_conversationId: string, options?: { reportsFailure?: boolean }) => {
    captured.deleteOptions = options;
    return { mutateAsync: captured.deleteTerminal };
  },
}));

const ZSH: TerminalInfo = { id: "t1", name: "zsh", session: "s1", running: true };

function host(overrides: Partial<WorkspaceTabsHostProps> = {}) {
  const onReveal = vi.fn();
  const props = {
    conversationId: "conv_host",
    width: 360,
    handleProps: { tabIndex: 0 },
    showFilesPanel: true,
    showGithubTab: true,
    showBrowserTab: false,
    changedCount: 0,
    changedFiles: [],
    subagentsWorking: 0,
    agentCount: 1,
    rootSessionId: null,
    terminalKeys: ["terminal:t1"],
    openTerminalTab: vi.fn(),
    maximized: false,
    onToggleMaximized: vi.fn(),
    permissionLevel: null,
    filesPanelSort: "alpha",
    onSortChange: vi.fn(),
    filesPanelShowHidden: false,
    onShowHiddenChange: vi.fn(),
    terminals: [ZSH],
    onReveal,
    ...overrides,
  } as WorkspaceTabsHostProps;
  const view = render(<WorkspaceTabsHost {...props} />);
  return {
    onReveal,
    rerender: (next: Partial<WorkspaceTabsHostProps>) =>
      view.rerender(<WorkspaceTabsHost {...props} {...next} />),
  };
}

beforeEach(() => {
  shellState.body = null;
  captured.panel = null;
  captured.deleteTerminal.mockClear();
});
afterEach(() => {
  cleanup();
  delete (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop;
  resetWorkspaceTabsSessionsForTests();
  window.localStorage.clear();
});

describe("WorkspaceTabsHost", () => {
  it("starts the diff highlighting workers with the sidebar, so Diffs finds them ready", () => {
    captured.warmDiffWorkers.mockClear();
    host();
    expect(captured.warmDiffWorkers).toHaveBeenCalled();
  });

  it("makes a collapsing rail inert a frame after the toggle, and an expanding one at once", async () => {
    const { rerender } = host({ open: true, inert: false });
    expect(captured.panel?.inert).toBe(false);
    rerender({ open: false, inert: true });
    // The toggle's own frame leaves the rail's subtree alone; the panel keeps focus out of it.
    expect(captured.panel?.inert).toBe(false);
    await act(async () => {
      await new Promise((resolve) => {
        requestAnimationFrame(() => resolve(undefined));
      });
    });
    await vi.waitFor(() => expect(captured.panel?.inert).toBe(true));
    rerender({ open: true, inert: false });
    expect(captured.panel?.inert).toBe(false);
  });

  it("keeps focus out while any change to inert is deferred, also with the rail still open", async () => {
    // A rail dragged to no width goes inert while it stays open.
    const { rerender } = host({ open: true, inert: false });
    expect(captured.panel?.inertPending).toBe(false);
    rerender({ open: true, inert: true });
    expect(captured.panel?.inert).toBe(false);
    expect(captured.panel?.inertPending).toBe(true);
    await act(async () => {
      await new Promise((resolve) => {
        requestAnimationFrame(() => resolve(undefined));
      });
    });
    await vi.waitFor(() => expect(captured.panel?.inert).toBe(true));
    expect(captured.panel?.inertPending).toBe(false);
  });

  it("asks in the Close shell dialog before a shell's tab closes, then ends it", async () => {
    const user = userEvent.setup();
    host();
    let closing!: Promise<boolean>;
    act(() => {
      closing = captured.panel!.confirmCloseShell("terminal:t1");
    });
    expect(await screen.findByText("zsh · s1")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Close shell" }));
    await expect(closing).resolves.toBe(true);

    await expect(captured.panel!.endShell("terminal:t1")).resolves.toBe(true);
    expect(captured.deleteTerminal).toHaveBeenCalledWith("t1");
  });

  it("names the job a busy shell runs in the Close shell dialog", async () => {
    vi.spyOn(console, "info").mockImplementation(() => {});
    shellState.body = { state: "busy", foreground: "vim", background_jobs: 0 };
    host();
    act(() => {
      void captured.panel!.confirmCloseShell("terminal:t1");
    });
    expect(await screen.findByRole("dialog")).toHaveTextContent("vim is running in zsh · s1");
  });

  it("leaves a shell that won't end for the sidebar to report", async () => {
    host();
    captured.deleteTerminal.mockRejectedValueOnce(new Error("runner offline"));
    await expect(captured.panel!.endShell("terminal:t1")).resolves.toBe(false);
    expect(captured.deleteOptions).toEqual({ reportsFailure: false });
  });

  it("asks once in the Close shells dialog before a split's shells close together", async () => {
    const user = userEvent.setup();
    host({ terminals: [ZSH, { ...ZSH, id: "t2", name: "bash" }] });
    let closing!: Promise<boolean>;
    act(() => {
      closing = captured.panel!.confirmCloseShells(["terminal:t1", "terminal:t2"]);
    });
    expect(await screen.findByRole("heading", { name: "Close 2 shells?" })).toBeInTheDocument();
    expect(screen.getByText("zsh · s1 and bash · s1")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close shell" })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Close shells" }));
    await expect(closing).resolves.toBe(true);
  });

  it("binds Back and Forward, opening the sidebar before a step", async () => {
    // Files, then Changes in a new tab, so Back lands on Files.
    const { store } = workspaceTabsSession("conv_host");
    await act(() => store.open({ place: { kind: "files" } }, { opener: "user" }));
    await act(() =>
      store.open({ place: { kind: "changes" } }, { opener: "user", disposition: "new" }),
    );
    const placeShown = () => store.selectedTab()?.place.kind;
    const steps: string[] = [];
    const onReveal = vi.fn(() => steps.push(`reveal on ${placeShown()}`));
    host({ onReveal });
    expect(captured.panel?.historyCommands?.map((command) => command.id)).toEqual([
      "history:back",
      "history:forward",
    ]);

    await act(async () => captured.panel!.onHistoryGo!("back"));
    await vi.waitFor(() => expect(placeShown()).toBe("files"));
    expect(steps).toEqual(["reveal on changes"]);
    expect(
      registeredPaletteCommands().some((row) => row.id === "workspace:conv_host:history:back"),
    ).toBe(true);
  });

  describe("Back and Forward on a browser tab", () => {
    /** Files, then a browser tab, so the workspace's Back lands on Files. */
    async function onBrowserTab() {
      const { store } = workspaceTabsSession("conv_host");
      await act(() => store.open({ place: { kind: "files" } }, { opener: "user" }));
      await act(() =>
        store.open(
          { place: { kind: "web", url: "https://example.com/two" } },
          { opener: "user", disposition: "new" },
        ),
      );
      const tab = store.selectedTab()!;
      if (tab.binding?.kind !== "browser-view") throw new Error("no browser tab");
      return { store, viewId: browserViewId("conv_host", tab.binding.viewKey) };
    }
    function shell(overrides: Record<string, unknown> = {}) {
      const bridge = {
        kind: "electron",
        browserOpenOrNavigate: vi.fn(),
        browserGoBack: vi
          .fn()
          .mockResolvedValue({ ok: true, canGoBack: false, canGoForward: true }),
        browserGoForward: vi.fn().mockResolvedValue({ ok: true }),
        onBrowserNavState: () => () => {},
        ...overrides,
      };
      (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = bridge;
      return bridge;
    }
    const backLabel = () =>
      captured.panel?.historyCommands?.find((command) => command.direction === "back")?.menuLabel;
    afterEach(() => resetBrowserPageHistoryForTests());

    it("step the page while it can go that way, then the workspace", async () => {
      const bridge = shell();
      const { store, viewId } = await onBrowserTab();
      publishBrowserPageHistory(viewId, { canGoBack: true, canGoForward: false });
      const { onReveal } = host();
      expect(backLabel()).toBe("Back to the previous page");
      // ⌘K's row says it too, and runs the same step.
      const paletteBack = () =>
        registeredPaletteCommands().find((row) => row.id === "workspace:conv_host:history:back");
      expect(paletteBack()?.label).toBe("Go back in the page");

      await act(async () => captured.panel!.onHistoryGo!("back"));
      expect(bridge.browserGoBack).toHaveBeenCalledWith(viewId);
      expect(onReveal).toHaveBeenCalled();
      expect(store.selectedTab()?.place.kind).toBe("web");
      // At the page's first entry, Back is the workspace's again.
      await vi.waitFor(() => expect(backLabel()).toBe("Back to Files"));
      expect(paletteBack()?.label).toBe("Go back in the workspace");
      await act(async () => captured.panel!.onHistoryGo!("back"));
      await vi.waitFor(() => expect(store.selectedTab()?.place.kind).toBe("files"));
      expect(bridge.browserGoBack).toHaveBeenCalledTimes(1);
    });

    it("step the workspace on an older shell, whatever the page reported", async () => {
      const bridge = shell({ onBrowserNavState: undefined });
      const { store, viewId } = await onBrowserTab();
      publishBrowserPageHistory(viewId, { canGoBack: true, canGoForward: true });
      host();
      expect(backLabel()).toBe("Back to Files");
      await act(async () => captured.panel!.onHistoryGo!("back"));
      await vi.waitFor(() => expect(store.selectedTab()?.place.kind).toBe("files"));
      expect(bridge.browserGoBack).not.toHaveBeenCalled();
    });

    it("step the workspace from a page that hasn't said where it can go", async () => {
      const bridge = shell();
      const { store } = await onBrowserTab();
      host();
      await act(async () => captured.panel!.onHistoryGo!("back"));
      await vi.waitFor(() => expect(store.selectedTab()?.place.kind).toBe("files"));
      expect(bridge.browserGoBack).not.toHaveBeenCalled();
    });
  });

  describe("a focused browser page's app chords", () => {
    function desktopBridge() {
      const browserSetForwardedChords = vi.fn().mockResolvedValue({ ok: true });
      (window as unknown as { omnigentDesktop?: unknown }).omnigentDesktop = {
        kind: "electron",
        browserSetForwardedChords,
        onBrowserForwardedInput: () => () => {},
      };
      const listedCodes = () =>
        ((browserSetForwardedChords.mock.lastCall?.[0] ?? []) as { code?: string }[]).flatMap(
          (chord) => chord.code ?? [],
        );
      return { browserSetForwardedChords, listedCodes };
    }

    it("are asked for by the sidebar that binds history, Reopen once a tab can reopen", async () => {
      const bridge = desktopBridge();
      const { store } = workspaceTabsSession("conv_host");
      await act(() => store.open({ place: { kind: "files" } }, { opener: "user" }));
      await act(() =>
        store.open({ place: { kind: "changes" } }, { opener: "user", disposition: "new" }),
      );
      host();
      expect(bridge.listedCodes()).toEqual(["KeyN", "KeyW", "KeyF"]);

      await act(() => store.close(store.selectedTab()!.id, {}));
      await vi.waitFor(() =>
        expect(bridge.listedCodes()).toEqual(["KeyN", "KeyW", "KeyT", "KeyF"]),
      );
    });

    it("leave full screen's chord with the page where the sidebar can't fill the window", () => {
      const bridge = desktopBridge();
      const { rerender } = host({ placement: "drawer" });
      expect(bridge.listedCodes()).toEqual(["KeyN", "KeyW"]);
      rerender({ placement: "rail", contained: true });
      expect(bridge.listedCodes()).toEqual(["KeyN", "KeyW"]);
    });

    it("are left with the page by a cell that doesn't bind history", () => {
      const bridge = desktopBridge();
      host({ bindsHistory: false });
      expect(bridge.browserSetForwardedChords).not.toHaveBeenCalled();
    });
  });

  it("leaves Back and Forward to the cell that binds them", () => {
    host({ bindsHistory: false });
    expect(captured.panel?.onHistoryGo).toBeUndefined();
    expect(registeredPaletteCommands().some((row) => row.id.includes("history"))).toBe(false);
  });
});

describe("WorkspaceTabsHost moving through an agent tree", () => {
  const ROOT = "conv_root";
  const CHILD = "conv_child";
  const agentsTabs = (sessionId: string) =>
    workspaceTabsSession(sessionId)
      .store.tabs()
      .filter((tab) => "place" in tab && tab.place.kind === "agents");
  const selectedKind = (sessionId: string) =>
    workspaceTabsSession(sessionId).store.selectedTab()?.place.kind;

  async function onAgentsTab(sessionId: string) {
    await act(async () => {
      await workspaceTabsSession(sessionId).store.open(
        { place: { kind: "agents" } },
        { opener: "user" },
      );
    });
  }

  it("shows the Agents tab in the chat it moves to, also over the tab that chat remembers", async () => {
    await act(async () => {
      await workspaceTabsSession(CHILD).store.open(
        { place: { kind: "files" } },
        { opener: "user" },
      );
    });
    const { rerender } = host({ conversationId: ROOT, rootSessionId: ROOT });
    await onAgentsTab(ROOT);
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT }));
    expect(selectedKind(CHILD)).toBe("agents");
    // Back to the root on its Agents tab reuses that tab rather than opening another.
    await act(async () => rerender({ conversationId: ROOT, rootSessionId: ROOT }));
    expect(selectedKind(ROOT)).toBe("agents");
    expect(agentsTabs(ROOT)).toHaveLength(1);
  });

  it("opens the Agents tab once the chat it moved to finds its root in the same tree", async () => {
    const { rerender } = host({ conversationId: ROOT, rootSessionId: ROOT });
    await onAgentsTab(ROOT);
    // A link to a sub-agent not loaded yet: its root reads as itself until its ancestry arrives.
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: CHILD }));
    expect(agentsTabs(CHILD)).toHaveLength(0);
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT }));
    expect(selectedKind(CHILD)).toBe("agents");
  });

  it("opens the Agents tab once the chat it moved to has loaded", async () => {
    const { rerender } = host({ conversationId: ROOT, rootSessionId: ROOT });
    await onAgentsTab(ROOT);
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: CHILD, pending: true }));
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT, pending: true }));
    expect(agentsTabs(CHILD)).toHaveLength(0);
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT, pending: false }));
    expect(selectedKind(CHILD)).toBe("agents");
  });

  const openFiles = async (sessionId: string) => {
    await workspaceTabsSession(sessionId).store.open(
      { place: { kind: "files" } },
      { opener: "user" },
    );
  };
  it.each<[string, () => Promise<unknown>]>([
    ["picks another tab", () => openFiles(CHILD)],
    [
      "fills its New tab in place",
      async () => {
        const { store } = workspaceTabsSession(CHILD);
        const newTab = store.selectedTabId()!;
        expect(store.fillNewTab(newTab, { kind: "changes" })).toBe(newTab);
      },
    ],
    [
      "switches to another tab and back",
      async () => {
        const { store } = workspaceTabsSession(CHILD);
        const arrived = store.selectedTabId()!;
        await store.open({ place: { kind: "changes" } }, { opener: "user" });
        expect(store.selectedTabId()).not.toBe(arrived);
        expect(store.select(arrived)).toBe(true);
      },
    ],
  ])("keeps the chat's tabs once the user %s while its root is loading", async (_case, act_) => {
    // The chat it moves to was left on Files, beside its New tab.
    await act(async () => {
      await openFiles(CHILD);
      await openWorkspaceNewTab(CHILD);
    });
    const { rerender } = host({ conversationId: ROOT, rootSessionId: ROOT });
    await onAgentsTab(ROOT);
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: CHILD }));
    const shown = () => workspaceTabsSession(CHILD).store.selectedTab()?.place.kind;
    await act(async () => {
      await act_();
    });
    const before = { kind: shown(), id: workspaceTabsSession(CHILD).store.selectedTabId() };
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT }));
    expect(agentsTabs(CHILD)).toHaveLength(0);
    expect({ kind: shown(), id: workspaceTabsSession(CHILD).store.selectedTabId() }).toEqual(
      before,
    );
  });

  it("keeps a tab picked while the chat it moved to was still loading", async () => {
    const { rerender } = host({ conversationId: ROOT, rootSessionId: ROOT });
    await onAgentsTab(ROOT);
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT, pending: true }));
    await act(async () => {
      await openFiles(CHILD);
    });
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT, pending: false }));
    expect(selectedKind(CHILD)).toBe("files");
    expect(agentsTabs(CHILD)).toHaveLength(0);
  });

  it("leaves the chat's own tab when the move leaves the tree or starts on another tab", async () => {
    const { rerender } = host({ conversationId: ROOT, rootSessionId: ROOT });
    await onAgentsTab(ROOT);
    // Another tree: its chat keeps its New tab.
    await act(async () => rerender({ conversationId: "conv_other", rootSessionId: "conv_other" }));
    expect(selectedKind("conv_other")).toBe("new");
    await act(async () => rerender({ conversationId: ROOT, rootSessionId: ROOT }));
    await act(async () => {
      await workspaceTabsSession(ROOT).store.open({ place: { kind: "files" } }, { opener: "user" });
    });
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT }));
    expect(agentsTabs(CHILD)).toHaveLength(0);
  });

  it("leaves a grid cell that doesn't bind history alone", async () => {
    const { rerender } = host({ conversationId: ROOT, rootSessionId: ROOT, bindsHistory: false });
    await onAgentsTab(ROOT);
    await act(async () => rerender({ conversationId: CHILD, rootSessionId: ROOT }));
    expect(agentsTabs(CHILD)).toHaveLength(0);
  });
});
