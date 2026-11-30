import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { useLayoutEffect } from "react";
import { toast } from "sonner";
import { afterEach, describe, expect, it, vi } from "vitest";
import { emitBrowserActionRequest } from "@/lib/browserActionBus";
import { parseBrowserViewId } from "@/lib/browserTabs";
import { writeOpenLinksInApp } from "@/lib/linkOpenPreferences";
import { maybeOpenLinkInApp } from "@/lib/openLinkInApp";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import {
  SESSION_HOST_PROTOCOL,
  SSH_PREVIEW_PROTOCOL,
  type BrowserNavigationResult,
} from "@/lib/nativeBridge";
import { getSessionSlim } from "@/lib/sessionsApi";
import type * as SessionsApi from "@/lib/sessionsApi";
import type * as Identity from "@/lib/identity";
import { getCurrentUserId, resolveIdentity } from "@/lib/identity";
import type { Session } from "@/lib/types";
import { writeBrowserAgentToolsEnabled } from "@/components/BrowserPane/agentTools/preferences";
import { loadTabs } from "@/components/BrowserPane/agentTools/tabStore";
import { fakeMainTabs } from "@/components/BrowserPane/agentTools/fakeMainTabs";
import {
  AGENT_BROWSER_TAB_ID,
  browserViewId,
  browserViewOwnerId,
  closeBrowserView,
  openAgentBrowserTab,
  openBrowserTab,
  useBrowserTabs,
} from "./useBrowserTabs";

const identityListeners = vi.hoisted(() => new Set<() => void>());

vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
vi.mock("@/hooks/useHosts", () => ({ fetchHosts: vi.fn(async () => []) }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof Identity>()),
  getCurrentUserId: vi.fn(() => "user-a"),
  resolveIdentity: vi.fn(async () => "user-a"),
  subscribeIdentity: (listener: () => void) => {
    identityListeners.add(listener);
    return () => identityListeners.delete(listener);
  },
}));

// Unknown hosts stay public-only unless a test gives the session one.
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  getSessionSlim: vi.fn(async () => {
    throw new Error("offline");
  }),
}));

afterEach(() => {
  cleanup();
  identityListeners.clear();
  localStorage.clear();
  Reflect.deleteProperty(window, "omnigentDesktop");
  vi.mocked(getSessionSlim).mockReset();
  vi.mocked(getCurrentUserId).mockReset();
  vi.mocked(resolveIdentity).mockReset();
  vi.mocked(toast.error).mockClear();
});

describe("browser tab titles", () => {
  interface Page {
    url?: string;
    title?: string;
  }
  type Probe = Page & { exists: boolean; pendingUrl?: string };
  type Listener = (page: Page & { conversationId: string }) => void;

  it.each<[string, Probe | undefined, string]>([
    ["page title", { exists: true, url: "https://docs.example/guide", title: " Guide " }, "Guide"],
    [
      "older shell without titles",
      { exists: true, url: "https://docs.example/guide" },
      "docs.example",
    ],
    [
      "URL as title",
      { exists: true, url: "https://docs.example/guide", title: "https://docs.example/guide" },
      "docs.example",
    ],
    [
      "scheme-free URL as title",
      { exists: true, url: "https://docs.example/guide", title: "docs.example/guide" },
      "docs.example",
    ],
    [
      "initial navigation",
      { exists: true, url: "about:blank", pendingUrl: "https://docs.example/guide", title: "" },
      "docs.example",
    ],
    ["blank page", { exists: true, url: "about:blank", title: "" }, "Browser 2"],
    ["blank URL as title", { exists: true, url: "about:blank", title: "about:blank" }, "Browser 2"],
    ["older shell without metadata methods", undefined, "Browser 2"],
  ])("restores the label for %s", async (_scenario, page, label) => {
    openBrowserTab("session-a", "known");
    Object.assign(window, {
      omnigentDesktop: page ? { browserHasView: vi.fn().mockResolvedValue(page) } : {},
    });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    await waitFor(() => expect(result.current.labelFor("known", 1)).toBe(label));
  });

  it.each([
    "ready",
    "delayed",
    "delayed with a live update",
    "retried",
    "retried with a live update",
    "another window",
    "another window opened later",
    "live view opened later",
  ] as const)("labels a tab whose view is gone with identity %s", async (identityState) => {
    let finishIdentity!: (userId: string) => void;
    const pendingIdentity = new Promise<string>((resolve) => {
      finishIdentity = resolve;
    });
    const retried = identityState.startsWith("retried");
    const elsewhere = identityState === "another window";
    const refreshPage =
      identityState.startsWith("another window") || identityState === "live view opened later";
    if (identityState !== "ready" && !refreshPage) {
      vi.mocked(getCurrentUserId).mockReturnValue(null);
      vi.mocked(resolveIdentity).mockReturnValue(retried ? Promise.resolve(null) : pendingIdentity);
    }
    openBrowserTab("session-a", "restored");
    writeSessionWorkspaceState("session-a", {
      browserPages: {
        restored: { url: "https://docs.example/guide", title: "Guide", owner: "user-a" },
      },
    });
    const onBrowserUrlChanged = vi.fn<(listener: Listener) => () => void>(() => () => {});
    const browserHasView = vi.fn().mockResolvedValue({ exists: false, elsewhere });
    Object.assign(window, {
      omnigentDesktop: {
        browserHasView,
        onBrowserUrlChanged,
      },
    });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    const live = identityState.endsWith("with a live update");
    if (refreshPage) {
      await waitFor(() => expect(result.current.labelFor("restored", 0)).toBe("Guide"));
      if (identityState === "live view opened later") {
        browserHasView.mockResolvedValue({ exists: true, url: "https://docs.example/newer" });
      } else {
        // The other window saves its new address without emitting a local URL event.
        act(() =>
          writeSessionWorkspaceState("session-a", {
            browserPages: {
              restored: { url: "https://docs.example/newer", title: "Newer", owner: "user-a" },
            },
          }),
        );
      }
      expect(await result.current.pageUrl("restored")).toBe("https://docs.example/newer");
      return;
    }
    if (identityState !== "ready") {
      await waitFor(() => expect(resolveIdentity).toHaveBeenCalled());
      expect(result.current.labelFor("restored", 0)).toBe("Browser 1");
      if (live) {
        act(() =>
          onBrowserUrlChanged.mock.calls.at(-1)![0]({
            conversationId: browserViewId("session-a", "restored"),
            url: "https://docs.example/live",
            title: "Live guide",
          }),
        );
      }
    }
    await act(async () => {
      vi.mocked(getCurrentUserId).mockReturnValue("user-a");
      finishIdentity("user-a");
      await pendingIdentity;
      if (retried) for (const listener of identityListeners) listener();
    });
    await waitFor(() =>
      expect(result.current.labelFor("restored", 0)).toBe(live ? "Live guide" : "Guide"),
    );
    expect(await result.current.pageUrl("restored")).toBe(
      live ? "https://docs.example/live" : "https://docs.example/guide",
    );
  });

  it.each(["ready", "recovered", "newer", "rejected", "closed", "unmounted"])(
    "saves the initial live-view page with identity %s",
    async (scenario) => {
      if (scenario !== "ready") {
        vi.mocked(getCurrentUserId).mockReturnValue(null);
        vi.mocked(resolveIdentity).mockResolvedValue(null);
      }
      openBrowserTab("session-a", "opened");
      let changed!: Listener;
      let closed!: (view: { conversationId: string }) => void;
      Object.assign(window, {
        omnigentDesktop: {
          browserHasView: vi.fn().mockResolvedValue({
            exists: true,
            url: "about:blank",
            pendingUrl: "https://docs.example/guide",
            title: "",
          }),
          onBrowserUrlChanged: (callback: Listener) => {
            changed = callback;
            return () => {};
          },
          onBrowserViewClosed: (callback: typeof closed) => {
            closed = callback;
            return () => {};
          },
        },
      });
      const { result, unmount } = renderHook(() => useBrowserTabs("session-a"));
      await waitFor(() => expect(result.current.labelFor("opened", 0)).toBe("docs.example"));
      if (scenario !== "ready") {
        expect(readSessionWorkspaceState("session-a").browserPages).toBeUndefined();
      }
      act(() => {
        const conversationId = browserViewId("session-a", "opened");
        if (scenario === "newer") changed({ conversationId, url: "https://docs.example/newer" });
        if (scenario === "rejected")
          changed({ conversationId, url: "https://app.example/?sid=synthetic" });
        if (scenario === "closed") closed({ conversationId });
        if (scenario === "unmounted") unmount();
        vi.mocked(getCurrentUserId).mockReturnValue("user-a");
        for (const listener of identityListeners) listener();
      });
      await waitFor(() =>
        expect(readSessionWorkspaceState("session-a").browserPages).toEqual(
          scenario === "ready" || scenario === "recovered" || scenario === "rejected"
            ? {
                opened: { url: "https://docs.example/guide", owner: "user-a" },
              }
            : scenario === "newer"
              ? { opened: { url: "https://docs.example/newer", owner: "user-a" } }
              : undefined,
        ),
      );
    },
  );

  it("updates a background title without changing selection or accepting an older probe", async () => {
    openBrowserTab("session-a", "background");
    openBrowserTab("session-a", "selected");
    let finishProbe!: (page: Probe) => void;
    const probe = new Promise<Probe>((resolve) => {
      finishProbe = resolve;
    });
    const browserHasView = vi.fn().mockReturnValue(probe);
    const onBrowserUrlChanged = vi
      .fn<(listener: Listener) => () => void>()
      .mockImplementation(() => vi.fn());
    Object.assign(window, {
      omnigentDesktop: { browserHasView, onBrowserUrlChanged },
    });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    const update = onBrowserUrlChanged.mock.calls.at(-1)![0];
    const background = {
      conversationId: browserViewId("session-a", "background"),
      url: "https://docs.example/guide",
      title: "Live guide",
    };
    act(() => update(background));
    act(() =>
      update({
        ...background,
        conversationId: browserViewId("session-b", "background"),
        title: "Other session",
      }),
    );
    const subscriptions = onBrowserUrlChanged.mock.calls.length;
    const probes = browserHasView.mock.calls.length;
    act(() => result.current.select("background"));
    act(() => result.current.select("selected"));
    expect(onBrowserUrlChanged).toHaveBeenCalledTimes(subscriptions);
    expect(browserHasView).toHaveBeenCalledTimes(probes);
    await act(async () => {
      finishProbe({ exists: true, url: background.url, title: "Old guide" });
    });
    expect(result.current.labelFor("background", 0)).toBe("Live guide");
    expect(result.current.selected).toBe("selected");

    act(() => update({ ...background, title: "", url: "https://next.example/untitled" }));
    expect(result.current.labelFor("background", 0)).toBe("next.example");
    await act(() => result.current.close("background"));
    act(() => onBrowserUrlChanged.mock.calls.at(-1)![0](background));
    expect(result.current.labelFor("background", 0)).toBe("Browser 1");
    expect(result.current.selected).toBe("selected");
  });

  it("discards stale probes and listeners when switching sessions or unmounting", async () => {
    openBrowserTab("session-a", "shared-tab-id");
    openBrowserTab("session-b", "shared-tab-id");
    const finish = new Map<string, (page: Probe) => void>();
    const onBrowserUrlChanged = vi
      .fn<(listener: Listener) => () => void>()
      .mockImplementation(() => vi.fn());
    Object.assign(window, {
      omnigentDesktop: {
        browserHasView: (viewId: string) =>
          new Promise<Probe>((resolve) => {
            finish.set(viewId, resolve);
          }),
        onBrowserUrlChanged,
      },
    });
    const hook = renderHook(({ conversationId }) => useBrowserTabs(conversationId), {
      initialProps: { conversationId: "session-a" },
    });
    const viewA = browserViewId("session-a", "shared-tab-id");
    const viewB = browserViewId("session-b", "shared-tab-id");
    const updateA = onBrowserUrlChanged.mock.calls.at(-1)![0];
    act(() => updateA({ conversationId: viewA, title: "Session A" }));
    expect(hook.result.current.labelFor("shared-tab-id", 0)).toBe("Session A");

    hook.rerender({ conversationId: "session-b" });
    await act(async () => {
      finish.get(viewA)!({ exists: true, title: "Stale A probe" });
      updateA({ conversationId: viewA, title: "Stale A event" });
    });
    expect(hook.result.current.labelFor("shared-tab-id", 0)).toBe("Browser 1");
    const updateB = onBrowserUrlChanged.mock.calls.at(-1)![0];
    act(() => updateB({ conversationId: viewB, title: "Session B" }));
    expect(hook.result.current.labelFor("shared-tab-id", 0)).toBe("Session B");

    hook.unmount();
    await act(async () => {
      finish.get(viewB)!({ exists: true, title: "Unmounted probe" });
      updateB({ conversationId: viewB, title: "Unmounted event" });
    });
    for (const subscription of onBrowserUrlChanged.mock.results) {
      expect(subscription.value).toHaveBeenCalledOnce();
    }
  });
});

describe("browserViewOwnerId", () => {
  it("round-trips browserViewId for agent and user-opened tabs", () => {
    expect(browserViewOwnerId(browserViewId("conv a", AGENT_BROWSER_TAB_ID))).toBe("conv a");
    expect(browserViewOwnerId(browserViewId("conv a", "tab-two"))).toBe("conv a");
  });

  it("returns malformed or undecodable view IDs unchanged", () => {
    for (const viewId of [
      "browser-tab:conv",
      "browser-tab:conv_a:",
      "browser-tab:%ZZ:tab",
      "browser-tab:%E0%A4%A:tab",
    ]) {
      expect(browserViewOwnerId(viewId)).toBe(viewId);
      expect(parseBrowserViewId(viewId)).toEqual({
        conversationId: viewId,
        tabId: AGENT_BROWSER_TAB_ID,
      });
    }
  });
});

describe("closeBrowserView", () => {
  it("closes the session's view and says whether it went", async () => {
    const browserClose = vi
      .fn()
      .mockResolvedValueOnce({ ok: true })
      .mockResolvedValueOnce({ ok: false });
    await expect(closeBrowserView("session-a", "tab-1", { browserClose })).resolves.toBe(true);
    expect(browserClose).toHaveBeenCalledWith(browserViewId("session-a", "tab-1"));
    await expect(closeBrowserView("session-a", "tab-1", { browserClose })).resolves.toBe(false);
  });

  it("counts a failed close as kept, and has nothing to close without a view host", async () => {
    const browserClose = vi.fn().mockRejectedValue(new Error("gone"));
    await expect(closeBrowserView("session-a", "tab-1", { browserClose })).resolves.toBe(false);
    await expect(closeBrowserView("session-a", "tab-1", undefined)).resolves.toBe(true);
  });
});

describe("browser soft tabs", () => {
  it("persists a pending close even if the workspace unmounts", async () => {
    let finishClose!: (value: { ok: boolean }) => void;
    const browserClose = vi.fn(
      () =>
        new Promise<{ ok: boolean }>((resolve) => {
          finishClose = resolve;
        }),
    );
    Object.assign(window, { omnigentDesktop: { browserClose } });
    const { result, unmount } = renderHook(() => useBrowserTabs("session-a"));
    act(() => result.current.add());
    const pendingClose = result.current.close(result.current.selected!);
    unmount();
    await act(async () => {
      finishClose({ ok: true });
      await pendingClose;
    });
    expect(readSessionWorkspaceState("session-a").openBrowsers).toEqual([]);
  });

  it("does not clobber a tab added after remount while a close resolves", async () => {
    let finishClose!: (value: { ok: boolean }) => void;
    const browserClose = vi.fn(
      () =>
        new Promise<{ ok: boolean }>((resolve) => {
          finishClose = resolve;
        }),
    );
    Object.assign(window, { omnigentDesktop: { browserClose } });

    const first = renderHook(() => useBrowserTabs("session-a"));
    act(() => first.result.current.add());
    const firstId = first.result.current.selected!;
    act(() => first.result.current.add());
    const secondId = first.result.current.selected!;
    const pendingClose = first.result.current.close(firstId);
    first.unmount();

    const second = renderHook(() => useBrowserTabs("session-a"));
    act(() => second.result.current.add());
    const thirdId = second.result.current.selected!;

    await act(async () => {
      finishClose({ ok: true });
      await pendingClose;
    });
    second.unmount();
    const reopened = renderHook(() => useBrowserTabs("session-a"));
    expect(reopened.result.current.tabs).toEqual([secondId, thirdId]);
    expect(reopened.result.current.selected).toBe(thirdId);
    expect(readSessionWorkspaceState("session-a")).toEqual({
      openBrowsers: [secondId, thirdId],
      selectedBrowserId: thirdId,
    });
  });

  it("creates independent views and restores the selection on remount", () => {
    const first = renderHook(() => useBrowserTabs("session-a"));
    expect(first.result.current.viewId).toBeNull();
    act(() => first.result.current.add());
    const firstId = first.result.current.selected!;
    act(() => first.result.current.add());
    const secondId = first.result.current.selected!;
    expect(secondId).not.toBe(firstId);
    expect(first.result.current.tabs).toEqual([firstId, secondId]);
    expect(browserViewId("session-a", firstId)).not.toBe(browserViewId("session-b", firstId));
    first.unmount();
    const restored = renderHook(() => useBrowserTabs("session-a"));
    expect(restored.result.current.selected).toBe(secondId);
    expect(restored.result.current.tabs).toEqual([firstId, secondId]);
    const other = renderHook(() => useBrowserTabs("session-b"));
    expect(other.result.current.tabs).toEqual([]);
  });

  it.each([
    {
      name: "refuses it",
      open: () => Promise.resolve({ ok: false, error: "browser view cap reached — close one" }),
      error: "browser view cap reached — close one",
    },
    {
      name: "fails",
      open: () => Promise.reject(new Error("disconnected")),
      error: "Error: disconnected",
    },
  ])("adds no tab when the view for a reopened page $name", async ({ open, error }) => {
    Object.assign(window, { omnigentDesktop: { browserOpenOrNavigate: vi.fn(open) } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    let outcome: { ok: boolean; error?: string } | undefined;
    await act(async () => {
      outcome = await result.current.reopen("https://example.com/");
    });
    expect(outcome).toEqual({ ok: false, error });
    expect(result.current.tabs).toEqual([]);
  });

  it("reports a failure when the reopened tab can't be recorded, and closes its view", async () => {
    const main = fakeMainTabs();
    main.otherWindow("session-a", (r) => ({ ...r, tabs: ["kept"], selected: "kept" }));
    const browserClose = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, {
      omnigentDesktop: {
        browserOpenOrNavigate: vi.fn().mockResolvedValue({ ok: true }),
        browserClose,
        onBrowserTabsChanged: main.onBrowserTabsChanged,
        browserTabs: async (args: Record<string, unknown>) =>
          args.op === "update" ? { ok: false, error: "disk full" } : main.browserTabs(args),
      },
    });
    writeBrowserAgentToolsEnabled(true);
    await loadTabs("session-a");
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    await waitFor(() => expect(result.current.tabs).toEqual(["kept"]));
    let outcome: { ok: boolean; error?: string } | undefined;
    await act(async () => {
      outcome = await result.current.reopen("https://example.com/");
    });
    expect(outcome).toEqual({ ok: false, error: "disk full" });
    expect(browserClose).toHaveBeenCalledTimes(1);
    expect(result.current.tabs).toEqual(["kept"]);
  });

  it("commits the incoming session's selection in its first render after a switch", () => {
    writeSessionWorkspaceState("session-a", {
      openBrowsers: ["a-tab"],
      selectedBrowserId: "a-tab",
    });
    writeSessionWorkspaceState("session-b", {
      openBrowsers: ["b-tab"],
      selectedBrowserId: "b-tab",
    });
    const committed: (string | null)[] = [];
    const { rerender } = renderHook(
      ({ id }) => {
        const browsers = useBrowserTabs(id);
        useLayoutEffect(() => {
          committed.push(browsers.selected);
        });
        return browsers;
      },
      { initialProps: { id: "session-a" } },
    );
    rerender({ id: "session-b" });
    expect(committed).toEqual(["a-tab", "b-tab"]);
  });

  it("keeps a reopen that finishes after a session switch out of the session on screen", async () => {
    let finish: (result: { ok: boolean }) => void = () => {};
    const browserOpenOrNavigate = vi.fn(
      () =>
        new Promise<{ ok: boolean }>((resolve) => {
          finish = resolve;
        }),
    );
    Object.assign(window, { omnigentDesktop: { browserOpenOrNavigate } });
    writeSessionWorkspaceState("session-b", {
      openBrowsers: ["b-tab"],
      selectedBrowserId: "b-tab",
    });
    const { result, rerender } = renderHook(({ id }) => useBrowserTabs(id), {
      initialProps: { id: "session-a" },
    });
    let reopened: Promise<unknown> = Promise.resolve();
    act(() => {
      reopened = result.current.reopen("https://example.com/");
    });
    rerender({ id: "session-b" });
    await waitFor(() => expect(browserOpenOrNavigate).toHaveBeenCalled());
    await act(async () => {
      finish({ ok: true });
      await reopened;
    });

    expect(result.current.tabs).toEqual(["b-tab"]);
    expect(result.current.selected).toBe("b-tab");
    // The reopened tab still belongs to the session it was reopened in.
    expect(readSessionWorkspaceState("session-a").openBrowsers).toHaveLength(1);
  });

  it("selects a reopened tab only if nothing was selected after it was requested", async () => {
    const pending: ((result: { ok: boolean }) => void)[] = [];
    const browserOpenOrNavigate = vi.fn(
      () =>
        new Promise<{ ok: boolean }>((resolve) => {
          pending.push(resolve);
        }),
    );
    Object.assign(window, { omnigentDesktop: { browserOpenOrNavigate } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    let first: Promise<unknown> = Promise.resolve();
    let second: Promise<unknown> = Promise.resolve();
    act(() => {
      first = result.current.reopen("https://first.example/");
      second = result.current.reopen("https://second.example/");
    });
    // Each view opens once the session's host is looked up.
    await waitFor(() => expect(pending).toHaveLength(2));
    // The later request finishes first and keeps the selection when the earlier one lands.
    await act(async () => {
      pending[1]!({ ok: true });
      await second;
    });
    const secondTab = result.current.selected;
    await act(async () => {
      pending[0]!({ ok: true });
      await first;
    });
    expect(result.current.tabs).toHaveLength(2);
    expect(result.current.selected).toBe(secondTab);

    // A tab picked while a reopen is pending stays picked.
    let third: Promise<unknown> = Promise.resolve();
    act(() => {
      third = result.current.reopen("https://third.example/");
    });
    const picked = result.current.tabs[0]!;
    act(() => result.current.select(picked));
    await waitFor(() => expect(pending).toHaveLength(3));
    await act(async () => {
      pending[2]!({ ok: true });
      await third;
    });
    expect(result.current.tabs).toHaveLength(3);
    expect(result.current.selected).toBe(picked);
  });

  it("keeps a selection made after the rail remounted when an older reopen lands", async () => {
    let finish: (result: { ok: boolean }) => void = () => {};
    const browserOpenOrNavigate = vi.fn(
      () =>
        new Promise<{ ok: boolean }>((resolve) => {
          finish = resolve;
        }),
    );
    Object.assign(window, { omnigentDesktop: { browserOpenOrNavigate } });
    writeSessionWorkspaceState("session-a", {
      openBrowsers: ["a-1", "a-2"],
      selectedBrowserId: "a-1",
    });
    const first = renderHook(() => useBrowserTabs("session-a"));
    let reopened: Promise<unknown> = Promise.resolve();
    act(() => {
      reopened = first.result.current.reopen("https://example.com/");
    });
    await waitFor(() => expect(browserOpenOrNavigate).toHaveBeenCalled());
    // The rail goes away (Home) and comes back for the same session.
    first.unmount();
    const second = renderHook(() => useBrowserTabs("session-a"));
    act(() => second.result.current.select("a-2"));
    await act(async () => {
      finish({ ok: true });
      await reopened;
    });

    const saved = readSessionWorkspaceState("session-a");
    expect(saved.openBrowsers).toHaveLength(3);
    expect(saved.selectedBrowserId).toBe("a-2");
    // The rail on screen shows the reopened tab too, without moving the selection.
    expect(second.result.current.tabs).toEqual(saved.openBrowsers);
    expect(second.result.current.selected).toBe("a-2");
  });

  it.each(["switching sessions", "a remount"])(
    "keeps the tab shown after %s when an older reopen lands",
    async (away) => {
      let finish: (result: { ok: boolean }) => void = () => {};
      const browserOpenOrNavigate = vi.fn(
        () =>
          new Promise<{ ok: boolean }>((resolve) => {
            finish = resolve;
          }),
      );
      Object.assign(window, { omnigentDesktop: { browserOpenOrNavigate } });
      writeSessionWorkspaceState("session-a", { openBrowsers: ["a-1"], selectedBrowserId: "a-1" });
      const first = renderHook(({ id }) => useBrowserTabs(id), {
        initialProps: { id: "session-a" },
      });
      let reopened: Promise<unknown> = Promise.resolve();
      act(() => {
        reopened = first.result.current.reopen("https://example.com/");
      });
      await waitFor(() => expect(browserOpenOrNavigate).toHaveBeenCalled());
      let shown = first;
      if (away === "switching sessions") {
        first.rerender({ id: "session-b" });
        first.rerender({ id: "session-a" });
      } else {
        first.unmount();
        shown = renderHook(({ id }) => useBrowserTabs(id), { initialProps: { id: "session-a" } });
      }
      await act(async () => {
        finish({ ok: true });
        await reopened;
      });

      expect(shown.result.current.tabs).toHaveLength(2);
      expect(shown.result.current.selected).toBe("a-1");
    },
  );

  it("updates the strip when saving the tabs fails", async () => {
    const browserClose = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, { omnigentDesktop: { browserClose } });
    writeSessionWorkspaceState("session-a", {
      openBrowsers: ["a-1", "a-2"],
      selectedBrowserId: "a-1",
    });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    try {
      act(() => result.current.select("a-2"));
      expect(result.current.selected).toBe("a-2");
      await act(() => result.current.close("a-1"));
      expect(result.current.tabs).toEqual(["a-2"]);
    } finally {
      setItem.mockRestore();
    }
  });

  it("selects a reopened tab when a reopen requested after it fails", async () => {
    const pending: ((result: { ok: boolean; error?: string }) => void)[] = [];
    const browserOpenOrNavigate = vi.fn(
      () =>
        new Promise<{ ok: boolean; error?: string }>((resolve) => {
          pending.push(resolve);
        }),
    );
    Object.assign(window, { omnigentDesktop: { browserOpenOrNavigate } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    let first: Promise<unknown> = Promise.resolve();
    let second: Promise<unknown> = Promise.resolve();
    act(() => {
      first = result.current.reopen("https://first.example/");
      second = result.current.reopen("https://second.example/");
    });
    await waitFor(() => expect(pending).toHaveLength(2));
    await act(async () => {
      pending[1]!({ ok: false, error: "browser view cap reached" });
      await second;
    });
    await act(async () => {
      pending[0]!({ ok: true });
      await first;
    });
    expect(result.current.tabs).toHaveLength(1);
    expect(result.current.selected).toBe(result.current.tabs[0]);
  });

  it("asks the view for a tab's page when the strip hasn't loaded it", async () => {
    const browserHasView = vi
      .fn()
      .mockImplementationOnce(() => new Promise(() => {}))
      .mockResolvedValue({ exists: true, url: "https://example.com/" });
    Object.assign(window, { omnigentDesktop: { browserHasView } });
    writeSessionWorkspaceState("session-a", {
      openBrowsers: ["tab-1"],
      selectedBrowserId: "tab-1",
    });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    expect(result.current.urlFor("tab-1")).toBeUndefined();
    expect(await result.current.pageUrl("tab-1")).toBe("https://example.com/");
  });

  it("asks the view again when the strip's snapshot of it has no page yet", async () => {
    // The strip's first look finds no view yet; the view has opened by the time it closes.
    const browserHasView = vi
      .fn()
      .mockResolvedValueOnce({ exists: false })
      .mockResolvedValue({ exists: true, url: "about:blank", pendingUrl: "https://example.com/" });
    Object.assign(window, { omnigentDesktop: { browserHasView } });
    writeSessionWorkspaceState("session-a", {
      openBrowsers: ["tab-1"],
      selectedBrowserId: "tab-1",
    });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    await waitFor(() => expect(browserHasView).toHaveBeenCalledTimes(1));
    await act(async () => {});

    expect(await result.current.pageUrl("tab-1")).toBe("https://example.com/");
    expect(browserHasView).toHaveBeenCalledTimes(2);
  });

  it("adds and selects a reopened page's tab once its view opens", async () => {
    const browserOpenOrNavigate = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, { omnigentDesktop: { browserOpenOrNavigate } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    await act(async () => {
      await result.current.reopen("https://example.com/");
    });
    const tabId = result.current.selected!;
    expect(result.current.tabs).toEqual([tabId]);
    expect(browserOpenOrNavigate).toHaveBeenCalledWith(
      browserViewId("session-a", tabId),
      "https://example.com/",
      undefined,
      { force: true },
    );
  });

  it.each(["older shell", "same host after consent", "moved host during consent"])(
    "reopens with the host the session inherits: %s",
    async (scenario) => {
      const capable = scenario !== "older shell";
      const moved = scenario === "moved host during consent";
      let parentHost = "this-mac";
      const browserOpenOrNavigate = vi.fn().mockResolvedValue({ ok: true });
      if (capable) {
        browserOpenOrNavigate.mockImplementationOnce(async () => {
          if (moved) parentHost = "ungranted-host";
          return { ok: false, retryWithFreshHost: true, navigationRetryToken: "reopen" };
        });
      }
      Object.assign(window, {
        omnigentDesktop: {
          kind: "electron",
          browserOpenOrNavigate,
          getDesktopFeatures: capable ? async () => ({ sshLocalhostPreview: true }) : undefined,
        },
      });
      vi.mocked(getSessionSlim).mockImplementation(
        async (id: string) =>
          ({
            id,
            hostId: id === "parent" ? parentHost : null,
            parentSessionId: id === "session-a" ? "parent" : null,
            labels: {},
          }) as unknown as Session,
      );
      const { result } = renderHook(() => useBrowserTabs("session-a"));
      let reopened: BrowserNavigationResult | undefined;
      await act(async () => {
        reopened = await result.current.reopen("http://localhost:3000/");
      });
      const viewId = browserOpenOrNavigate.mock.calls[0][0];
      expect(viewId).toMatch(/^browser-tab:session-a:/);
      expect(browserOpenOrNavigate).toHaveBeenCalledWith(
        viewId,
        "http://localhost:3000/",
        undefined,
        {
          force: true,
          sourceHostId: "this-mac",
          sessionHostProtocol: SESSION_HOST_PROTOCOL,
          ...(capable ? { sshPreviewProtocol: SSH_PREVIEW_PROTOCOL } : {}),
        },
      );
      expect(browserOpenOrNavigate).toHaveBeenCalledTimes(capable && !moved ? 2 : 1);
      if (capable && !moved) {
        expect(browserOpenOrNavigate).toHaveBeenLastCalledWith(
          viewId,
          "http://localhost:3000/",
          undefined,
          expect.objectContaining({ navigationRetryToken: "reopen" }),
        );
      }
      expect(getSessionSlim).toHaveBeenCalledTimes(capable ? 4 : 2);
      expect(reopened?.ok).toBe(!moved);
      if (moved) {
        expect(reopened?.error).toContain("session host changed");
        expect(result.current.tabs).toEqual([]);
        expect(result.current.selected).toBeNull();
      } else {
        expect(viewId).toBe(browserViewId("session-a", result.current.selected!));
        expect(result.current.tabs).toEqual([result.current.selected]);
      }
    },
  );

  it("closes only the target view and selects a neighbor, then no browser", async () => {
    const browserClose = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, { omnigentDesktop: { browserClose } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    act(() => result.current.add());
    const firstId = result.current.selected!;
    act(() => result.current.add());
    const secondId = result.current.selected!;
    await act(() => result.current.close(secondId));
    expect(browserClose).toHaveBeenCalledWith(browserViewId("session-a", secondId));
    expect(result.current.selected).toBe(firstId);
    await act(() => result.current.close(firstId));
    expect(result.current.viewId).toBeNull();
    expect(readSessionWorkspaceState("session-a").openBrowsers).toEqual([]);
  });

  it("keeps the selection when closing a background tab or a close fails", async () => {
    const browserClose = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, { omnigentDesktop: { browserClose } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    act(() => result.current.add());
    const firstId = result.current.selected!;
    act(() => result.current.add());
    const secondId = result.current.selected!;
    await act(() => result.current.close(firstId));
    expect(result.current.selected).toBe(secondId);
    browserClose.mockRejectedValueOnce(new Error("disconnected"));
    let closed = "closed";
    await act(async () => {
      closed = await result.current.close(secondId);
    });
    expect(closed).toBe("failed");
    expect(result.current.tabs).toEqual([secondId]);
  });

  it("opens only the owning session's agent browser as a soft tab", () => {
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    act(() => result.current.add());
    const selected = result.current.selected;
    const event = {
      type: "browser_action_request" as const,
      actionId: "navigate-1",
      action: "navigate",
      args: {},
    };
    act(() => emitBrowserActionRequest(event, "session-b"));
    expect(result.current.selected).toBe(selected);
    act(() => emitBrowserActionRequest(event, "session-a"));
    expect(result.current.selected).toBe(AGENT_BROWSER_TAB_ID);
    expect(result.current.tabs).toEqual([selected, AGENT_BROWSER_TAB_ID]);
    expect(result.current.viewId).toBe("session-a");
    expect(result.current.agentBrowser).toBe(true);
  });

  it("does not consume browser actions while its rail is suspended", () => {
    const { result, rerender } = renderHook(({ active }) => useBrowserTabs("session-a", active), {
      initialProps: { active: false },
    });
    const event = {
      type: "browser_action_request" as const,
      actionId: "navigate-1",
      action: "navigate",
      args: {},
    };
    act(() => emitBrowserActionRequest(event, "session-a"));
    expect(result.current.tabs).toEqual([]);
    rerender({ active: true });
    act(() => emitBrowserActionRequest(event, "session-a"));
    expect(result.current.selected).toBe(AGENT_BROWSER_TAB_ID);
  });

  it("opens each Cmd/Ctrl-clicked page link once as a background tab of the clicked session", async () => {
    let openTab!: (request: { conversationId: string; url: string }) => void;
    const stopOpenTabs = vi.fn();
    const browserOpenOrNavigate = vi.fn().mockResolvedValue({ ok: true });
    const browserSetOpenTabSupported = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, {
      omnigentDesktop: {
        browserOpenOrNavigate,
        browserSetOpenTabSupported,
        onBrowserOpenTab: vi.fn((callback: typeof openTab) => {
          openTab = callback;
          return stopOpenTabs;
        }),
      },
    });
    vi.mocked(getSessionSlim).mockImplementation(
      async (id: string) =>
        ({
          id,
          hostId: id === "session-a" ? "this-mac" : "build-host",
          labels: {},
        }) as unknown as Session,
    );
    openBrowserTab("session-a", "clicked");
    openBrowserTab("session-b", "other");
    const rail = renderHook(() => useBrowserTabs("session-a"));
    const gridRail = renderHook(() => useBrowserTabs("session-a"));
    const otherSessionRail = renderHook(() => useBrowserTabs("session-b"));
    expect(browserSetOpenTabSupported.mock.calls).toEqual([[true]]);

    await act(async () => {
      openTab({
        conversationId: browserViewId("session-a", "clicked"),
        url: "http://localhost:3000/linked",
      });
    });
    await waitFor(() => expect(rail.result.current.tabs).toHaveLength(2));
    const newTab = rail.result.current.tabs[1];
    expect(rail.result.current.selected).toBe("clicked");
    expect(gridRail.result.current.tabs).toEqual(["clicked", newTab]);
    expect(browserOpenOrNavigate.mock.calls).toEqual([
      [
        browserViewId("session-a", newTab),
        "http://localhost:3000/linked",
        undefined,
        { force: true, sourceHostId: "this-mac", sessionHostProtocol: SESSION_HOST_PROTOCOL },
      ],
    ]);
    expect(otherSessionRail.result.current.tabs).toEqual(["other"]);

    await act(async () => {
      openTab({
        conversationId: browserViewId("session-b", "other"),
        url: "https://example.com/other",
      });
    });
    await waitFor(() => expect(otherSessionRail.result.current.tabs).toHaveLength(2));
    const otherNewTab = otherSessionRail.result.current.tabs[1];
    expect(otherSessionRail.result.current.selected).toBe("other");
    expect(browserOpenOrNavigate).toHaveBeenLastCalledWith(
      browserViewId("session-b", otherNewTab),
      "https://example.com/other",
      undefined,
      { force: true, sourceHostId: "build-host", sessionHostProtocol: SESSION_HOST_PROTOCOL },
    );
    expect(rail.result.current.tabs).toEqual(["clicked", newTab]);

    browserOpenOrNavigate.mockResolvedValueOnce({ ok: false, error: "browser view cap reached" });
    await act(async () => {
      openTab({ conversationId: "session-a", url: "https://example.com/eleventh" });
    });
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "Couldn't open the link in a new tab: browser view cap reached",
      ),
    );
    expect(rail.result.current.tabs).toEqual(["clicked", newTab]);

    rail.unmount();
    gridRail.unmount();
    expect(stopOpenTabs).not.toHaveBeenCalled();
    otherSessionRail.unmount();
    expect(stopOpenTabs).toHaveBeenCalledTimes(1);
    expect(browserSetOpenTabSupported.mock.calls).toEqual([[true], [false]]);
  });

  it("keeps existing and agent views when accepted links open independent tabs", async () => {
    const browserOpenOrNavigate = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, {
      omnigentDesktop: { kind: "electron", browserOpenOrNavigate },
    });
    writeOpenLinksInApp(true);
    openAgentBrowserTab("session-a");
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    act(() => result.current.add());
    const existingTab = result.current.selected!;

    await act(async () => {
      expect(maybeOpenLinkInApp("session-a", "https://example.com/first")).toBe(true);
    });
    const firstLinkTab = result.current.selected!;
    expect(firstLinkTab).toEqual(expect.any(String));
    expect(firstLinkTab).not.toBe(existingTab);
    expect(firstLinkTab).not.toBe(AGENT_BROWSER_TAB_ID);
    expect(result.current.agentBrowser).toBe(false);

    await act(async () => {
      expect(maybeOpenLinkInApp("session-a", "https://example.com/second")).toBe(true);
    });
    const secondLinkTab = result.current.selected!;
    expect(secondLinkTab).toEqual(expect.any(String));
    expect(secondLinkTab).not.toBe(firstLinkTab);
    expect(result.current.tabs).toEqual([
      AGENT_BROWSER_TAB_ID,
      existingTab,
      firstLinkTab,
      secondLinkTab,
    ]);
    expect(browserOpenOrNavigate.mock.calls.map(([viewId]) => viewId)).toEqual([
      browserViewId("session-a", firstLinkTab),
      browserViewId("session-a", secondLinkTab),
    ]);
    expect(readSessionWorkspaceState("session-a").selectedBrowserId).toBe(secondLinkTab);
    expect(openBrowserTab("session-a", secondLinkTab).tabs).toEqual(result.current.tabs);
  });

  it("closes and later recreates the agent browser soft tab", async () => {
    const browserClose = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, { omnigentDesktop: { browserClose } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    const event = {
      type: "browser_action_request" as const,
      actionId: "navigate-1",
      action: "navigate",
      args: {},
    };

    act(() => emitBrowserActionRequest(event, "session-a"));
    await act(() => result.current.close(AGENT_BROWSER_TAB_ID));
    expect(browserClose).toHaveBeenCalledWith("session-a");
    expect(result.current.tabs).toEqual([]);
    expect(result.current.selected).toBeNull();

    act(() => emitBrowserActionRequest(event, "session-a"));
    expect(result.current.tabs).toEqual([AGENT_BROWSER_TAB_ID]);
    expect(result.current.selected).toBe(AGENT_BROWSER_TAB_ID);
  });

  it("keeps a newer agent navigation that arrives while the close looks up its page", async () => {
    const browserClose = vi.fn().mockResolvedValue({ ok: true });
    Object.assign(window, { omnigentDesktop: { browserClose } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    const navigate = (actionId: string) =>
      emitBrowserActionRequest(
        { type: "browser_action_request", actionId, action: "navigate", args: {} },
        "session-a",
      );
    act(() => navigate("navigate-1"));
    let finishLookup: () => void = () => {};
    const lookup = new Promise<void>((resolve) => {
      finishLookup = resolve;
    });

    const pendingClose = result.current.close(AGENT_BROWSER_TAB_ID, { beforeClose: () => lookup });
    act(() => navigate("navigate-2"));
    let closed = "";
    await act(async () => {
      finishLookup();
      closed = await pendingClose;
    });

    // The navigation reuses the view, so the close must not destroy it.
    expect(browserClose).not.toHaveBeenCalled();
    expect(closed).toBe("kept");
    expect(result.current.tabs).toEqual([AGENT_BROWSER_TAB_ID]);
  });

  it("keeps a newer agent navigation when an earlier close resolves late", async () => {
    let finishClose!: (value: { ok: boolean }) => void;
    const browserClose = vi.fn(
      () =>
        new Promise<{ ok: boolean }>((resolve) => {
          finishClose = resolve;
        }),
    );
    Object.assign(window, { omnigentDesktop: { browserClose } });
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    const navigate = (actionId: string) =>
      emitBrowserActionRequest(
        {
          type: "browser_action_request",
          actionId,
          action: "navigate",
          args: {},
        },
        "session-a",
      );

    act(() => navigate("navigate-1"));
    const pendingClose = result.current.close(AGENT_BROWSER_TAB_ID);
    act(() => navigate("navigate-2"));
    await act(async () => {
      finishClose({ ok: true });
      await pendingClose;
    });

    expect(result.current.tabs).toEqual([AGENT_BROWSER_TAB_ID]);
    expect(result.current.selected).toBe(AGENT_BROWSER_TAB_ID);
  });

  it("still closes the agent view when a separate link tab opens during its close", async () => {
    let finishClose!: (value: { ok: boolean }) => void;
    Object.assign(window, {
      omnigentDesktop: {
        browserClose: () =>
          new Promise<{ ok: boolean }>((resolve) => {
            finishClose = resolve;
          }),
      },
    });
    openAgentBrowserTab("session-a");
    const { result } = renderHook(() => useBrowserTabs("session-a"));
    const pendingClose = result.current.close(AGENT_BROWSER_TAB_ID);
    act(() => openBrowserTab("session-a", "accepted-link"));
    await act(async () => {
      finishClose({ ok: true });
      await pendingClose;
    });

    expect(result.current.tabs).toEqual(["accepted-link"]);
    expect(result.current.selected).toBe("accepted-link");
  });

  it("keeps newer background navigation after switching sessions during a close", async () => {
    let finishClose!: (value: { ok: boolean }) => void;
    const browserClose = vi.fn(
      () =>
        new Promise<{ ok: boolean }>((resolve) => {
          finishClose = resolve;
        }),
    );
    Object.assign(window, { omnigentDesktop: { browserClose } });
    const hook = renderHook(({ conversationId }) => useBrowserTabs(conversationId), {
      initialProps: { conversationId: "session-a" },
    });

    act(() =>
      emitBrowserActionRequest(
        {
          type: "browser_action_request",
          actionId: "navigate-a-1",
          action: "navigate",
          args: {},
        },
        "session-a",
      ),
    );
    const pendingClose = hook.result.current.close(AGENT_BROWSER_TAB_ID);
    hook.rerender({ conversationId: "session-b" });
    act(() => openAgentBrowserTab("session-a"));
    await act(async () => {
      finishClose({ ok: true });
      await pendingClose;
    });

    expect(readSessionWorkspaceState("session-a")).toMatchObject({
      openBrowsers: [AGENT_BROWSER_TAB_ID],
      selectedBrowserId: AGENT_BROWSER_TAB_ID,
    });
  });
});
