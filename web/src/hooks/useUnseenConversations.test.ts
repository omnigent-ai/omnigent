import type * as UseUnseenConversationsModule from "./useUnseenConversations";

import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, onTestFinished, vi } from "vitest";

// `authenticatedFetch` is mocked so we can assert the read-state PUT
// round-trips without a server (the read path is the conversation list, fed
// directly via seedReadState). Declared via vi.hoisted so the (hoisted)
// vi.mock factory can reference it.
const { authFetch } = vi.hoisted(() => ({ authFetch: vi.fn() }));
vi.mock("@/lib/identity", () => ({ authenticatedFetch: authFetch }));

type Mod = typeof UseUnseenConversationsModule;

/**
 * The module keeps its read-state mirror in module-level singletons
 * (lastSeenMap / explicitlyUnread / seeded / hydrated), so each test
 * re-imports a fresh copy to reset that state. The mirror is also
 * localStorage-durable by design (dots survive reloads), so a fresh
 * *browser* additionally means clearing storage before the module
 * hydrates — tests that want the durability keep storage intact and
 * re-import via {@link reloadKeepingStorage}. PUTs resolve 204.
 */
async function loadFresh(): Promise<Mod> {
  localStorage.clear();
  return reloadKeepingStorage();
}

/** Re-import the module WITHOUT clearing storage (simulates a reload). */
async function reloadKeepingStorage(): Promise<Mod> {
  vi.resetModules();
  authFetch.mockReset();
  authFetch.mockResolvedValue({ ok: true, status: 204, json: async () => ({}) });
  return import("./useUnseenConversations");
}

/** The body of the most recent PUT, or undefined if none. */
function lastPutBody(): { last_seen: number; unread: boolean } | undefined {
  for (let i = authFetch.mock.calls.length - 1; i >= 0; i--) {
    const [, init] = authFetch.mock.calls[i] as [string, { method?: string; body?: string }];
    if (init?.method === "PUT" && init.body) return JSON.parse(init.body);
  }
  return undefined;
}

function putCount(): number {
  return authFetch.mock.calls.filter(([, i]) => (i as { method?: string })?.method === "PUT")
    .length;
}

function setWindowFocused(focused: boolean): void {
  vi.spyOn(document, "hasFocus").mockReturnValue(focused);
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("seedReadState", () => {
  it("seeds baselines and unread flags from the conversation list", async () => {
    const mod = await loadFresh();
    mod.seedReadState([
      { id: "conv-1", viewer_last_seen: 1_000 },
      { id: "conv-2", viewer_unread: true },
    ]);

    expect(mod.isConversationUnseen("conv-1", 2_000, "idle")).toBe(true); // 2000 > 1000
    expect(mod.isConversationUnseen("conv-1", 500, "idle")).toBe(false); // 500 < 1000
    expect(mod.isExplicitlyUnread("conv-2")).toBe(true);
  });

  it("ignores a stale list value — it can't clobber a local write", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);
    // User marks it unread locally (optimistic).
    mod.markConversationUnread("conv-1", 5_000);
    expect(mod.isExplicitlyUnread("conv-1")).toBe(true);

    // A stale poll arrives still showing it as seen — must be ignored.
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000, viewer_unread: false }]);
    expect(mod.isExplicitlyUnread("conv-1")).toBe(true);
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true);
  });

  it("keeps the mark-seen gate closed while the list is still loading (undefined)", async () => {
    // useSeedReadState(undefined) — the query hasn't loaded — must NOT flip
    // `hydrated`, or an automatic mark-seen on a deep-link/reload would write
    // a 'seen' baseline before the server's viewer_* arrives (clobbering a
    // cross-device unread). Only a loaded list (even empty []) releases it.
    const mod = await loadFresh();
    vi.useFakeTimers({ now: 5_000_000 });
    const { rerender } = renderHook(
      ({ c }: { c: readonly { id: string }[] | undefined }) => mod.useSeedReadState(c),
      { initialProps: { c: undefined as readonly { id: string }[] | undefined } },
    );

    // Loading: gate closed — mark-seen is a no-op (no baseline written).
    mod.markConversationSeen("conv-1");
    expect(mod.isConversationUnseen("conv-1", 6_000, "idle")).toBe(false);

    // Loaded (empty) list arrives: gate releases, mark-seen now writes.
    rerender({ c: [] });
    mod.markConversationSeen("conv-1");
    expect(mod.isConversationUnseen("conv-1", 6_000, "idle")).toBe(true); // 6000 > 5000 baseline
  });
});

describe("live cross-device merge", () => {
  it("adopts a newer server baseline from a list refresh — a read on another device clears the dot without a reload", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);
    const { result } = renderHook(() => mod.useUnseenTick());
    const before = result.current;
    expect(mod.isConversationUnseen("conv-1", 2_000, "idle")).toBe(true);

    // The other device read up to 3_000 and the next list refresh carries it.
    act(() => mod.seedReadState([{ id: "conv-1", viewer_last_seen: 3_000, viewer_unread: false }]));

    expect(mod.isConversationUnseen("conv-1", 2_000, "idle")).toBe(false);
    expect(result.current).not.toBe(before); // rows, Inbox and badge recompute now
    expect(putCount()).toBe(0); // adopting the server's value is not a local write

    // The merged baseline is durable: a reload served by a pod without this
    // user's read-state still reads the session as seen.
    const reloaded = await reloadKeepingStorage();
    reloaded.seedReadState([{ id: "conv-1", viewer_last_seen: null, updated_at: 2_000 }]);
    expect(reloaded.isConversationUnseen("conv-1", 2_000, "idle")).toBe(false);
  });

  it("keeps an explicitly-unread session visibly unread through a stale higher server read — a replica can't revert Mark as unread", async () => {
    const mod = await loadFresh();
    // Read up to 3_000 on the server, then Mark as unread here: the baseline
    // drops to 1_999 and the explicit flag is set.
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 3_000 }]);
    mod.markConversationUnread("conv-1", 2_000); // baseline 1_999 + override

    // A replica that missed the unread PUT still serves the old, higher read
    // (3_000, not unread). Raising the baseline to it would clear the dot, row
    // and badge and undo the action, so the merge skips an explicitly-unread row.
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 3_000, viewer_unread: false }]);

    // The dot, Inbox row and badge all read the unseen bit, so the session
    // stays visibly unread until read/reopened here; it reconciles on reload.
    expect(mod.isExplicitlyUnread("conv-1")).toBe(true);
    expect(mod.isConversationUnseen("conv-1", 2_500, "idle")).toBe(true);
  });

  it("adopts only the baseline live — a cross-device Mark as unread reconciles on the next reload", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);

    // A live refresh carrying another device's unread flag raises the baseline
    // but must not flag an already-seeded row unread on its own — a stale
    // replica serving a cleared flag would otherwise flip it straight back.
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 4_999, viewer_unread: true }]);
    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true); // 5000 > 4999 baseline

    // The explicit flag reconciles on the next full seed (a reload re-seeds
    // every row from scratch).
    const reloaded = await reloadKeepingStorage();
    reloaded.seedReadState([{ id: "conv-1", viewer_last_seen: 4_999, viewer_unread: true }]);
    expect(reloaded.isExplicitlyUnread("conv-1")).toBe(true);
  });

  it("ignores older, equal and missing server values — a stale replica can't lower the baseline or re-flag unread", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);
    mod.markConversationSeen("conv-1", 3_000);
    const { result } = renderHook(() => mod.useUnseenTick());
    const before = result.current;

    // Each stale value is applied and checked on its own, so an accepted older
    // one can't be repaired by a later equal value and slip past the assert.
    act(() => mod.seedReadState([{ id: "conv-1", viewer_last_seen: 2_000, viewer_unread: true }]));
    expect(mod.isConversationUnseen("conv-1", 2_500, "idle")).toBe(false); // older ignored
    act(() => mod.seedReadState([{ id: "conv-1", viewer_last_seen: 3_000, viewer_unread: true }]));
    expect(mod.isConversationUnseen("conv-1", 2_500, "idle")).toBe(false); // equal ignored
    act(() => mod.seedReadState([{ id: "conv-1", viewer_last_seen: null, viewer_unread: true }]));
    expect(mod.isConversationUnseen("conv-1", 2_500, "idle")).toBe(false); // missing ignored

    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
    expect(mod.isConversationUnseen("conv-1", 3_500, "idle")).toBe(true);
    expect(result.current).toBe(before); // ignored values must not notify subscribers
  });
});

describe("isConversationUnseen", () => {
  it("returns false with no baseline, when running, or when status is undefined", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);
    expect(mod.isConversationUnseen("missing", 2_000, "idle")).toBe(false);
    expect(mod.isConversationUnseen("conv-1", 2_000, "running")).toBe(false);
    expect(mod.isConversationUnseen("conv-1", 2_000, undefined)).toBe(false);
  });

  it("returns true when finished and updated_at exceeds the baseline", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);
    expect(mod.isConversationUnseen("conv-1", 2_000, "idle")).toBe(true);
    expect(mod.isConversationUnseen("conv-1", 2_000, "failed")).toBe(true);
    expect(mod.isConversationUnseen("conv-1", 1_000, "idle")).toBe(false); // equal, not greater
  });
});

describe("markConversationSeen", () => {
  it("does nothing before the first seed (reload-clobber guard)", async () => {
    const mod = await loadFresh();
    vi.useFakeTimers({ now: 5_000_000 });
    mod.markConversationSeen("conv-1");
    // No PUT, and no baseline recorded (can't clobber a server unread the
    // list is about to seed).
    expect(putCount()).toBe(0);
    expect(mod.isConversationUnseen("conv-1", 6_000, "idle")).toBe(false);
  });

  it("records the baseline and PUTs it after the first seed", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]); // flips hydrated, even for an empty list
    vi.useFakeTimers({ now: 5_000_000 });

    mod.markConversationSeen("conv-1");

    expect(mod.isConversationUnseen("conv-1", 4_000, "idle")).toBe(false); // 4000 < 5000 baseline
    expect(lastPutBody()).toEqual({ last_seen: 5_000, unread: false });
  });

  it("is a no-op for an explicitly-unread conversation", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 4_999, viewer_unread: true }]);
    authFetch.mockClear();

    mod.markConversationSeen("conv-1", 6_000);

    expect(authFetch).not.toHaveBeenCalled(); // guarded: no write, no PUT
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true);
  });
});

describe("seedRunUnreadBaseline", () => {
  it("pins the baseline just below updatedAt and makes the dot show via isConversationUnseen", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    authFetch.mockClear();

    mod.seedRunUnreadBaseline("conv-1", 5_000);

    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true);
    // Crucially: no explicitlyUnread override — markConversationSeen is not blocked.
    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
  });

  it("does NOT block markConversationSeen — opening the conversation clears the dot", async () => {
    // Regression: markConversationUnread set explicitlyUnread, blocking markConversationSeen
    // (useMarkConversationSeen's initial-mount guard skips clearUnreadOverride on a fresh
    // ChatPage mount). seedRunUnreadBaseline omits the override so the dot clears on open.
    const mod = await loadFresh();
    mod.seedReadState([]);
    vi.useFakeTimers({ now: 6_000_000 });
    setWindowFocused(true);

    mod.seedRunUnreadBaseline("conv-1", 5_000);
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true); // dot shows

    mod.markConversationSeen("conv-1"); // simulates ChatPage opening the conversation
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(false); // dot clears
  });
});

describe("isConversationUnread", () => {
  const SERVER_READ = { lastSeen: 5_000, unread: false };

  it("applies the server's read state when this client has none", async () => {
    const mod = await loadFresh();
    expect(mod.isConversationUnread("conv-1", 5_001, "idle", SERVER_READ)).toBe(true);
    expect(mod.isConversationUnread("conv-1", 5_000, "idle", SERVER_READ)).toBe(false);
    expect(mod.isConversationUnread("conv-1", 5_001, "running", SERVER_READ)).toBe(false);
    expect(mod.isConversationUnread("conv-1", 1, "idle", { lastSeen: null, unread: true })).toBe(
      true,
    );
    // Never seen anywhere and never flagged: read, as the sidebar seeds it.
    expect(
      mod.isConversationUnread("conv-1", 5_001, "idle", { lastSeen: null, unread: null }),
    ).toBe(false);
  });

  it("prefers this client's read state over the server snapshot", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    mod.markConversationSeen("conv-1", 6_000);
    expect(
      mod.isConversationUnread("conv-1", 5_500, "idle", { lastSeen: 5_000, unread: true }),
    ).toBe(false);
    mod.markConversationUnread("conv-2", 5_000);
    expect(
      mod.isConversationUnread("conv-2", 5_000, "idle", { lastSeen: 9_000, unread: false }),
    ).toBe(true);
  });

  it("takes a newer read from another device over an older one here", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    mod.markConversationSeen("conv-1", 100);
    // Read here at 100, updated at 150, read on another device at 200.
    expect(mod.isConversationUnread("conv-1", 150, "idle", { lastSeen: 200, unread: false })).toBe(
      false,
    );
    // An update after both reads is still unread.
    expect(mod.isConversationUnread("conv-1", 250, "idle", { lastSeen: 200, unread: false })).toBe(
      true,
    );
  });
});

describe("markConversationUnread", () => {
  it("pins the baseline just below updated_at and flags + PUTs unread", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    authFetch.mockClear();

    mod.markConversationUnread("conv-1", 5_000);

    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true);
    expect(mod.isExplicitlyUnread("conv-1")).toBe(true);
    expect(lastPutBody()).toEqual({ last_seen: 4_999, unread: true });
  });

  it("still defers to status — a running session shows no dot", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    mod.markConversationUnread("conv-1", 5_000);
    expect(mod.isConversationUnseen("conv-1", 5_000, "running")).toBe(false);
  });

  it("says so when the server refuses it; an automatic mark-seen stays quiet", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    const toasts: string[] = [];
    const onToast = (e: Event) =>
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    authFetch.mockResolvedValue({ ok: false, status: 429, json: async () => ({}) });

    mod.markConversationSeen("conv-2", 6_000);
    mod.markConversationUnread("conv-1", 5_000);
    await vi.waitFor(() => expect(authFetch).toHaveBeenCalledTimes(2));
    await vi.waitFor(() => expect(toasts).not.toEqual([]));

    expect(toasts).toEqual(["Couldn't sync the unread mark: rate limited. Try again shortly."]);
  });

  it("survives an automatic mark-seen (the active-thread clobber guard)", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    mod.markConversationUnread("conv-1", 5_000);
    mod.markConversationSeen("conv-1", 6_000); // suppressed by the override
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true);
  });
});

describe("markConversationRead", () => {
  it("clears the explicit-unread override and the dot, PUTting the read state", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    mod.markConversationUnread("conv-1", 5_000);
    authFetch.mockClear();
    // Client wall clock (4000) lags the row's updated_at (5000) — the
    // baseline must still clear the dot by anchoring at updated_at.
    vi.useFakeTimers({ now: 4_000_000 });

    mod.markConversationRead("conv-1", 5_000);

    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(false);
    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
    expect(lastPutBody()).toEqual({ last_seen: 5_000, unread: false });
  });

  it("anchors to the wall clock when it leads updated_at (captures unpolled updates)", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    mod.markConversationUnread("conv-1", 5_000);
    vi.useFakeTimers({ now: 6_000_000 });

    mod.markConversationRead("conv-1", 5_000);

    // An update from before the read (5_500 < the 6_000 read time) that the
    // poll hadn't delivered yet stays read.
    expect(mod.isConversationUnseen("conv-1", 5_500, "idle")).toBe(false);
  });

  it("applies before the first seed — explicit intent is exempt from the hydration gate", async () => {
    const mod = await loadFresh();
    // No seedReadState: the user acts before the conversation list loads.
    mod.markConversationUnread("conv-1", 5_000);
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true);

    mod.markConversationRead("conv-1", 5_000);

    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(false);
    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
  });
});

describe("clearUnreadOverride", () => {
  it("removes the override, PUTs the cleared state, and re-enables mark-seen", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 4_999, viewer_unread: true }]);
    authFetch.mockClear();

    mod.clearUnreadOverride("conv-1");

    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
    expect(lastPutBody()).toEqual({ last_seen: 4_999, unread: false });
    mod.markConversationSeen("conv-1", 5_000); // now takes hold
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(false);
  });
});

describe("isExplicitlyUnread", () => {
  it("tracks the explicit-unread override and clears on reopen", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
    mod.markConversationUnread("conv-1", 5_000);
    expect(mod.isExplicitlyUnread("conv-1")).toBe(true);
    mod.clearUnreadOverride("conv-1");
    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
  });
});

describe("useUnseenTick", () => {
  it("re-renders subscribers when the mirror is written", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    const { result } = renderHook(() => mod.useUnseenTick());
    const before = result.current;
    act(() => mod.markConversationUnread("conv-1", 5_000));
    expect(result.current).not.toBe(before);
  });

  it("stays at 0 without re-rendering when disabled", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    let renders = 0;
    const { result } = renderHook(() => {
      renders += 1;
      return mod.useUnseenTick(false);
    });
    const rendersBefore = renders;
    act(() => mod.markConversationUnread("conv-1", 5_000));
    expect(result.current).toBe(0);
    expect(renders).toBe(rendersBefore);
  });
});

describe("useConversationReadState", () => {
  it("does not re-render a row whose read state did not change", async () => {
    const mod = await loadFresh();
    mod.seedReadState([
      { id: "conv-1", viewer_last_seen: 1_000 },
      { id: "conv-2", viewer_last_seen: 1_000 },
    ]);
    let conv1Renders = 0;
    let conv2Renders = 0;
    const conv1 = renderHook(() => {
      conv1Renders += 1;
      return mod.useConversationReadState("conv-1", 2_000, "idle");
    });
    const conv2 = renderHook(() => {
      conv2Renders += 1;
      return mod.useConversationReadState("conv-2", 2_000, "idle");
    });
    const conv2Before = conv2Renders;

    act(() => mod.markConversationSeen("conv-1", 2_000));

    expect(conv1.result.current.unseen).toBe(false);
    expect(conv1Renders).toBeGreaterThan(1);
    expect(conv2.result.current.unseen).toBe(true);
    expect(conv2Renders).toBe(conv2Before);
  });

  it("reports the explicit-unread bit independently of automatic unseen state", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);
    const { result } = renderHook(() => mod.useConversationReadState("conv-1", 2_000, "running"));

    act(() => mod.markConversationUnread("conv-1", 2_000));

    expect(result.current).toEqual({ unseen: false, explicitlyUnread: true });
  });

  it("re-renders a stable row's unread dot when the background-work hold changes", async () => {
    const mod = await loadFresh();
    const { showsUnreadFor } = await import("@/lib/sessionMute");
    const { writeHoldNotificationsForBackgroundWork } =
      await import("@/lib/backgroundWorkNotifications");
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);
    const row = { id: "conv-1", labels: {}, status: "idle", background_work_running: true };
    const { result } = renderHook(() =>
      showsUnreadFor(row, mod.useConversationReadState(row.id, 2_000, row.status).unseen),
    );
    expect(result.current).toBe(true);

    act(() => {
      writeHoldNotificationsForBackgroundWork(true);
    });
    expect(result.current).toBe(false);
    act(() => {
      writeHoldNotificationsForBackgroundWork(false);
    });
    expect(result.current).toBe(true);
  });
});

describe("useMarkConversationSeen", () => {
  it("marks the active thread seen on mount when focused (after seed)", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    setWindowFocused(true);
    vi.useFakeTimers({ now: 5_000_000 });

    renderHook(() => mod.useMarkConversationSeen("conv-1", 4_000));

    expect(mod.isConversationUnseen("conv-1", 4_000, "idle")).toBe(false);
    expect(lastPutBody()).toEqual({ last_seen: 5_000, unread: false });
  });

  it("anchors the baseline to the viewed updated_at when the server clock leads the client", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    setWindowFocused(true);
    // Client wall clock (5000) lags the server updated_at (6000) the user is
    // reading — clock skew between the hosted server and the desktop app.
    vi.useFakeTimers({ now: 5_000_000 });

    renderHook(() => mod.useMarkConversationSeen("conv-1", 6_000));

    // The just-read idle turn must not reappear as unseen, and the synced
    // baseline is the viewed updated_at, not the lagging wall clock.
    expect(mod.isConversationUnseen("conv-1", 6_000, "idle")).toBe(false);
    expect(lastPutBody()).toEqual({ last_seen: 6_000, unread: false });
  });

  it("does NOT mark seen while the window is blurred", async () => {
    const mod = await loadFresh();
    mod.seedReadState([]);
    setWindowFocused(false);
    vi.useFakeTimers({ now: 5_000_000 });

    renderHook(() => mod.useMarkConversationSeen("conv-1", 4_000));

    expect(mod.isConversationUnseen("conv-1", 6_000, "idle")).toBe(false); // no baseline written
  });

  it("preserves a seeded explicit-unread on reload (first mount does not clear)", async () => {
    // Reload landing back on /c/conv-1: the list seeds the server's unread,
    // and the first mount must neither clear the override nor mark seen.
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 4_999, viewer_unread: true }]);
    setWindowFocused(true);

    renderHook(() => mod.useMarkConversationSeen("conv-1", 5_000));

    expect(mod.isExplicitlyUnread("conv-1")).toBe(true);
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true);
  });

  it("clears the override on a genuine in-app reopen (id changes while mounted)", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 4_999, viewer_unread: true }]);
    setWindowFocused(true);
    vi.useFakeTimers({ now: 9_000_000 });

    const { rerender } = renderHook(({ id }) => mod.useMarkConversationSeen(id, 5_000), {
      initialProps: { id: "conv-1" as string },
    });
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(true); // still unread after mount

    rerender({ id: "conv-2" }); // navigate away
    rerender({ id: "conv-1" }); // reopen → override cleared, marked seen

    expect(mod.isExplicitlyUnread("conv-1")).toBe(false);
    expect(mod.isConversationUnseen("conv-1", 5_000, "idle")).toBe(false);
  });
});

describe("pod-independent read-state (replica sharding)", () => {
  it("seeds a read-as-of-load baseline when the server has no read-state", async () => {
    // Under replica sharding the list can be served by a pod that never
    // saw this user's read-state PUT (viewer_last_seen: null). The seed
    // falls back to the row's updated_at, so a turn finishing AFTER load
    // still lights the dot — previously the null seed froze the dot off.
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: null, updated_at: 1_000 }]);
    expect(mod.isConversationUnseen("conv-1", 1_000, "idle")).toBe(false); // read as of load
    expect(mod.isConversationUnseen("conv-1", 1_500, "idle")).toBe(true); // turn after load
  });

  it("keeps baselines across a reload via localStorage, even when the serving pod can't", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000, updated_at: 1_000 }]);
    mod.markConversationSeen("conv-1", 2_000);
    expect(mod.isConversationUnseen("conv-1", 1_500, "idle")).toBe(false);

    // Reload lands on a pod with no read-state for this user: the stored
    // baseline survives, so the already-read turn stays read (no false
    // dot) and only genuinely newer activity lights it.
    const reloaded = await reloadKeepingStorage();
    reloaded.seedReadState([{ id: "conv-1", viewer_last_seen: null, updated_at: 1_500 }]);
    expect(reloaded.isConversationUnseen("conv-1", 1_500, "idle")).toBe(false);
    expect(reloaded.isConversationUnseen("conv-1", 2_500, "idle")).toBe(true);
  });

  it("max-merges the server seed: a newer cross-device read wins, an older one can't lower", async () => {
    const mod = await loadFresh();
    mod.seedReadState([{ id: "conv-1", viewer_last_seen: 1_000 }]);
    mod.markConversationSeen("conv-1", 3_000);

    // Another device read up to 5_000 and its PUT landed on the pod now
    // serving the list → the higher server value wins on reload.
    const newer = await reloadKeepingStorage();
    newer.seedReadState([{ id: "conv-1", viewer_last_seen: 5_000 }]);
    expect(newer.isConversationUnseen("conv-1", 4_000, "idle")).toBe(false);

    // A pod holding only a STALE server value cannot lower the local
    // baseline (last-seen is monotonic).
    const stale = await reloadKeepingStorage();
    stale.seedReadState([{ id: "conv-1", viewer_last_seen: 100 }]);
    expect(stale.isConversationUnseen("conv-1", 4_000, "idle")).toBe(false);
    expect(stale.isConversationUnseen("conv-1", 6_000, "idle")).toBe(true);
  });
});
