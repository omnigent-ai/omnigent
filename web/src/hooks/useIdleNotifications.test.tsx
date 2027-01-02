import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type * as BrowserNotifications from "@/lib/browserNotifications";
import type * as NativeBridge from "@/lib/nativeBridge";
import {
  useConversations as useTestConversations,
  useConversations,
} from "@/hooks/useConversations";

// `serverRows` follows the displayed rows unless a test sets the server's own counts.
const serverRowsOverride = vi.hoisted(() => ({ rows: undefined as Conversation[] | undefined }));
vi.mock("@/hooks/useSidebarData", () => ({
  useLoadedConversations: () => {
    const loaded = useTestConversations();
    const displayed = loaded.data?.pages.flatMap((page) => page.data) ?? [];
    return { ...loaded, serverRows: serverRowsOverride.rows ?? displayed };
  },
}));
import { cleanup, renderHook, act } from "@testing-library/react";

const navigateMock = vi.fn();
// The hook consumes `useNavigate` from the routing IoC seam (@/lib/routing),
// not react-router-dom directly, so mock the seam. Mocking react-router-dom
// instead breaks because @/lib/routing imports other primitives (useParams, …)
// from it that this partial mock wouldn't provide.
vi.mock("@/lib/routing", () => ({ useNavigate: () => navigateMock }));

vi.mock("@/hooks/useConversations", () => ({ useConversations: vi.fn() }));

vi.mock("@/lib/browserNotifications", async (importOriginal) => ({
  ...(await importOriginal<typeof BrowserNotifications>()),
  getNotificationPermission: vi.fn(),
  requestNotificationPermission: vi.fn(),
}));

// Keep notification-mode calls on the real nativeBridge wrappers. Only the
// unrelated bridge outputs are spies; tests install a fake Electron preload below.
vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<typeof NativeBridge>()),
  setBadgeCount: vi.fn().mockResolvedValue(undefined),
  // Returns an unsubscribe fn; tests that exercise native click routing
  // capture the registered callback via this mock's calls.
  onNativeNotificationActivated: vi.fn().mockReturnValue(() => {}),
  // In-app routing reuses the same navigate; tests don't assert on it,
  // but the hook calls it on mount, so it must be a no-op fn (not undefined).
  onOpenPath: vi.fn().mockReturnValue(() => {}),
}));

// The turn-end notification body is enriched by an async fetch of the agent's
// final message text. Mock it so tests don't hit the network; default to
// `undefined` so the body falls back to the generic IDLE_BODY the existing
// assertions expect. Specific tests override the resolved value.
vi.mock("@/lib/lastAssistantText", () => ({
  fetchLastAssistantText: vi.fn().mockResolvedValue(undefined),
}));

import type { Conversation } from "@/hooks/useConversations";
import {
  getNotificationPermission,
  requestNotificationPermission,
} from "@/lib/browserNotifications";
import { onNativeNotificationActivated, setBadgeCount } from "@/lib/nativeBridge";
import { fetchLastAssistantText } from "@/lib/lastAssistantText";
import { clearSessionMuteState, setMutedProjects } from "@/lib/sessionMute";
import {
  HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY,
  writeHoldNotificationsForBackgroundWork,
} from "@/lib/backgroundWorkNotifications";
import {
  resetReadStateForTests,
  markConversationSeen,
  seedReadState,
} from "@/hooks/useUnseenConversations";
import { useIdleNotifications } from "./useIdleNotifications";

const useConvMock = vi.mocked(useConversations);
const getPermMock = vi.mocked(getNotificationPermission);
const requestPermMock = vi.mocked(requestNotificationPermission);
interface DeliveredNotification {
  title: string;
  body?: string;
  tag?: string;
  navigatePath?: string;
  onClick?: () => void;
}

const showMock = vi.fn<(params: DeliveredNotification) => void>();
const onNativeActivatedMock = vi.mocked(onNativeNotificationActivated);
const setBadgeMock = vi.mocked(setBadgeCount);
const fetchPreviewMock = vi.mocked(fetchLastAssistantText);

type NotificationMode = "when-away" | "always";
let getNotificationMode = vi.fn<() => Promise<NotificationMode>>();
let notificationModeChanged: ((mode: NotificationMode) => void) | undefined;

function installNotificationPreload() {
  return Object.assign(window, {
    omnigentDesktop: {
      kind: "electron",
      notify: async (params: DeliveredNotification) => {
        showMock(params);
        return true;
      },
      getNotificationMode: () => getNotificationMode(),
      onNotificationModeChanged: (callback: (mode: NotificationMode) => void) => {
        notificationModeChanged = callback;
        return () => {
          if (notificationModeChanged === callback) notificationModeChanged = undefined;
        };
      },
    },
  }).omnigentDesktop;
}

/**
 * Flush pending microtasks so the async turn-end notification path (preview
 * fetch -> showNotification) resolves before assertions. The idle branch
 * fires the toast inside a resolved promise; the elicitation path is
 * synchronous and doesn't need this.
 */
async function flushPreview(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

// Turn-end notifications are now DEFERRED by a settle window (see
// IDLE_SETTLE_MS in the hook): a running→idle edge schedules a timer that only
// fires if the session stays idle. Advance past the window, then flush the
// async preview fetch, so the deferred toast resolves before assertions. Only
// setTimeout/clearTimeout are faked (below), so React's microtask-based act
// scheduling and promises stay real.
const SETTLE_MS = 10_000;
async function settle(): Promise<void> {
  await act(async () => {
    vi.advanceTimersByTime(SETTLE_MS);
    await Promise.resolve();
    await Promise.resolve();
  });
}

function conv(id: string, status: Conversation["status"], pendingElicitations = 0): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    status,
    pending_elicitations_count: pendingElicitations,
  };
}

/** Shape a conversations list into the useConversations return value. */
function setConversations(list: Conversation[]): void {
  useConvMock.mockReturnValue({
    data: { pages: [{ data: list }] },
  } as unknown as ReturnType<typeof useConversations>);
}

/** Force the window-focus reading used by the hook (document.hasFocus). */
function setWindowFocused(focused: boolean): void {
  vi.spyOn(document, "hasFocus").mockReturnValue(focused);
}

beforeEach(() => {
  serverRowsOverride.rows = undefined;
  // Fake only the timers the settle uses, leaving Date/microtasks/etc. real so
  // React's act scheduling and the preview promise keep working.
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  navigateMock.mockReset();
  showMock.mockReset();
  const notificationConstructor = vi.fn(function (
    this: Notification,
    title: string,
    options?: NotificationOptions,
  ) {
    Object.assign(this, { close: vi.fn(), onclick: null });
    const delivered: DeliveredNotification = {
      title,
      body: options?.body,
      tag: options?.tag,
      onClick: () => this.onclick?.(new Event("click")),
    };
    showMock(delivered);
  });
  Object.assign(notificationConstructor, {
    permission: "granted",
    requestPermission: vi.fn().mockResolvedValue("granted"),
  });
  vi.stubGlobal("Notification", notificationConstructor);
  requestPermMock.mockReset();
  setBadgeMock.mockClear();
  onNativeActivatedMock.mockClear();
  onNativeActivatedMock.mockReturnValue(() => {});
  fetchPreviewMock.mockReset();
  fetchPreviewMock.mockResolvedValue(undefined);
  getPermMock.mockReturnValue("granted");
  Reflect.deleteProperty(window, "omnigentDesktop");
  getNotificationMode = vi.fn().mockResolvedValue("when-away");
  notificationModeChanged = undefined;
  // Default: window NOT focused, so attention events surface (the common
  // "user looked away" case). Focus-specific tests override this.
  setWindowFocused(false);
  setConversations([]);
  // The badge derivation reads the real last-seen baselines from the
  // in-memory read-state mirror (useUnseenConversations is intentionally
  // NOT mocked); start each test with a clean slate, and seed an empty list
  // to flip `hydrated` so markConversationSeen writes (it is gated until the
  // first seed to avoid the reload-clobber race).
  resetReadStateForTests();
  seedReadState([]);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  clearSessionMuteState();
  localStorage.removeItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY);
});

describe("useIdleNotifications turn-end transitions", () => {
  // By default, background work outliving the turn does not hold its notification.
  it.each([false, true])(
    "notifies when a session goes running -> idle while not actively viewed (background work=%s)",
    async (backgroundWork) => {
      const row = (status: Conversation["status"]) => ({
        ...conv("a", status),
        background_work_running: backgroundWork,
      });
      setConversations([row("running")]);
      const { rerender } = renderHook(() => useIdleNotifications());

      setConversations([row("idle")]);
      rerender();
      await settle();

      // running -> idle on an unviewed session, once settled, fires one toast.
      expect(showMock).toHaveBeenCalledOnce();
      expect(showMock.mock.calls[0][0]).toMatchObject({
        title: "a",
        body: "Agent finished and is ready for your input.",
        tag: "omnigent:session:a",
      });
    },
  );

  it("uses the agent's final message text as the body when available", async () => {
    fetchPreviewMock.mockResolvedValue("Fixed the badge bug and shipped it.");
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());

    setConversations([conv("a", "idle")]);
    rerender();
    await settle();

    // The preview text replaces the generic body; fetched for this session.
    expect(fetchPreviewMock).toHaveBeenCalledWith("a");
    expect(showMock.mock.calls[0][0]).toMatchObject({
      title: "a",
      body: "Fixed the badge bug and shipped it.",
    });
  });

  it.each([false, true])(
    "stays silent when the session is muted while its preview loads, then removed=%s",
    async (removed) => {
      let resolvePreview: (text: string) => void = () => {};
      fetchPreviewMock.mockReturnValue(
        new Promise<string>((resolve) => {
          resolvePreview = resolve;
        }),
      );
      setConversations([conv("a", "running")]);
      const { rerender } = renderHook(() => useIdleNotifications());
      setConversations([conv("a", "idle")]);
      rerender();
      await settle();
      expect(fetchPreviewMock).toHaveBeenCalledWith("a");

      setConversations([{ ...conv("a", "idle"), labels: { "omnigent.muted": "1" } }]);
      rerender();
      // Archiving (or any other removal) must not lose the observed mute.
      if (removed) {
        setConversations([]);
        rerender();
      }
      await act(async () => {
        resolvePreview("Fixed the badge bug and shipped it.");
        await Promise.resolve();
      });

      expect(showMock).not.toHaveBeenCalled();

      // Unmuting permits the next completion without opening the session.
      fetchPreviewMock.mockResolvedValue("Another turn finished.");
      setConversations([conv("a", "running")]);
      rerender();
      setConversations([conv("a", "idle")]);
      rerender();
      await settle();
      expect(showMock).toHaveBeenCalledOnce();
      expect(showMock.mock.calls[0][0].body).toBe("Another turn finished.");
    },
  );

  it("navigates to the conversation when the notification is clicked", async () => {
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();

    showMock.mock.calls[0][0].onClick?.();
    // Click routes to the session's chat page.
    expect(navigateMock).toHaveBeenCalledWith("/c/a");
  });

  it("routes to the conversation when the desktop shell reports a notification click", async () => {
    installNotificationPreload();
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    await flushPreview();

    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock.mock.calls[0][0].navigatePath).toBe("/c/a");

    // The hook registers one native-activation listener; grab its callback
    // and simulate the shell delivering a clicked notification's path.
    expect(onNativeActivatedMock).toHaveBeenCalledOnce();
    const activatedCb = onNativeActivatedMock.mock.calls[0][0];
    act(() => {
      activatedCb("/c/a");
    });

    expect(navigateMock).toHaveBeenCalledWith("/c/a");
  });

  it("does not notify on a fresh load with already-idle sessions", () => {
    setConversations([conv("a", "idle")]);
    renderHook(() => useIdleNotifications());
    expect(showMock).not.toHaveBeenCalled();
  });

  it("does not notify on a steady-state idle refresh", async () => {
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([conv("a", "idle")]);
    rerender();
    // Let the first turn-end settle and fire, then clear it so the steady-state
    // refresh below is the only thing the assertion sees.
    await settle();
    showMock.mockClear();

    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });

  it("defers a turn-end until the settle window — not immediate", async () => {
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());

    setConversations([conv("a", "idle")]);
    rerender();
    await flushPreview();
    // Held back to confirm the agent is really done, not just between steps.
    expect(showMock).not.toHaveBeenCalled();

    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it.each(["its cue settles", "its preview loads"] as const)(
    "stays silent when the session's project is muted while %s",
    async (phase) => {
      let resolvePreview: (text: string) => void = () => {};
      fetchPreviewMock.mockReturnValue(
        new Promise<string>((resolve) => {
          resolvePreview = resolve;
        }),
      );
      const filed = (status: Conversation["status"]) => ({ ...conv("a", status), project_id: "p" });
      setConversations([filed("running")]);
      const { rerender } = renderHook(() => useIdleNotifications());
      // Stable rows, as the real list serves them between polls.
      const idle = [filed("idle")];
      serverRowsOverride.rows = idle;
      setConversations(idle);
      rerender();

      // Muting a project changes no row, so no poll lands before delivery.
      const muteProject = () =>
        act(() => setMutedProjects([{ id: "p", name: "Factory", muted: true }], null));
      if (phase === "its cue settles") muteProject();
      await settle();
      if (phase === "its preview loads") {
        expect(fetchPreviewMock).toHaveBeenCalledWith("a");
        muteProject();
      }
      await act(async () => {
        resolvePreview("Finished the worker task.");
        await Promise.resolve();
      });

      expect(showMock).not.toHaveBeenCalled();
    },
  );

  it.each([
    ["its cue settles", "p_new", false],
    ["its cue settles", "p_old", true],
    ["its preview loads", "p_new", false],
    ["its preview loads", "p_old", true],
  ] as const)(
    "checks the project a session moved to while %s: muting %s notifies=%s",
    async (phase, mutedProject, notifies) => {
      let resolvePreview: (text: string) => void = () => {};
      fetchPreviewMock.mockReturnValue(
        new Promise<string>((resolve) => {
          resolvePreview = resolve;
        }),
      );
      const filed = (status: Conversation["status"], projectId: string) => ({
        ...conv("a", status),
        project_id: projectId,
      });
      setConversations([filed("running", "p_old")]);
      const { rerender } = renderHook(() => useIdleNotifications());
      const finished = [filed("idle", "p_old")];
      serverRowsOverride.rows = finished;
      setConversations(finished);
      rerender();

      const moveThenMute = () => {
        // An idle session's move is a plain row update: no new transition re-arms the cue.
        const moved = [filed("idle", "p_new")];
        serverRowsOverride.rows = moved;
        setConversations(moved);
        rerender();
        act(() => setMutedProjects([{ id: mutedProject, name: mutedProject, muted: true }], null));
      };
      if (phase === "its cue settles") moveThenMute();
      await settle();
      if (phase === "its preview loads") {
        expect(fetchPreviewMock).toHaveBeenCalledWith("a");
        moveThenMute();
      }
      await act(async () => {
        resolvePreview("Finished the worker task.");
        await Promise.resolve();
      });

      if (notifies) expect(showMock).toHaveBeenCalledOnce();
      else expect(showMock).not.toHaveBeenCalled();
    },
  );

  it.each(["its cue settles", "its preview loads"] as const)(
    "delivers when the project is unmuted again while %s, even after a poll saw it muted",
    async (phase) => {
      let resolvePreview: (text: string) => void = () => {};
      fetchPreviewMock.mockReturnValue(
        new Promise<string>((resolve) => {
          resolvePreview = resolve;
        }),
      );
      const filed = (status: Conversation["status"], updatedAt = 0) => ({
        ...conv("a", status),
        project_id: "p",
        updated_at: updatedAt,
      });
      setConversations([filed("running")]);
      const { rerender } = renderHook(() => useIdleNotifications());
      const finished = [filed("idle")];
      serverRowsOverride.rows = finished;
      setConversations(finished);
      rerender();

      const muteThenPollThenUnmute = () => {
        act(() => setMutedProjects([{ id: "p", name: "Factory", muted: true }], null));
        // A poll lands while the project is muted: a changed row, but no new transition.
        const polled = [filed("idle", 1)];
        serverRowsOverride.rows = polled;
        setConversations(polled);
        rerender();
        act(() => setMutedProjects([{ id: "p", name: "Factory", muted: false }], null));
      };
      if (phase === "its cue settles") muteThenPollThenUnmute();
      await settle();
      if (phase === "its preview loads") {
        expect(fetchPreviewMock).toHaveBeenCalledWith("a");
        muteThenPollThenUnmute();
      }
      await act(async () => {
        resolvePreview("Finished the worker task.");
        await Promise.resolve();
      });

      expect(showMock).toHaveBeenCalledOnce();
    },
  );

  it("cancels the deferred cue when the agent resumes (a step, not the end)", async () => {
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());

    setConversations([conv("a", "idle")]); // step finished -> schedule the cue
    rerender();
    setConversations([conv("a", "running")]); // next step -> cancel it
    rerender();

    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });

  it("notifies once at the end of a multi-step run, not per step", async () => {
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());

    // running -> idle -> running -> idle -> running -> idle (final idle stays).
    for (const status of ["idle", "running", "idle", "running", "idle"] as const) {
      setConversations([conv("a", status)]);
      rerender();
    }

    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });
});

describe("useIdleNotifications elicitation transitions", () => {
  it("notifies a focused active conversation in native always mode", async () => {
    setWindowFocused(true);
    installNotificationPreload();
    getNotificationMode.mockResolvedValue("always");
    setConversations([conv("a", "running", 0)]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));
    await flushPreview();

    setConversations([conv("a", "running", 1)]);
    rerender();

    expect(showMock).toHaveBeenCalledOnce();
  });

  it("notifies when pending_elicitations_count increases (0 -> 1)", () => {
    setConversations([conv("a", "running", 0)]);
    const { rerender } = renderHook(() => useIdleNotifications());

    setConversations([conv("a", "running", 1)]);
    rerender();

    // A new elicitation on a running session is an "asks for input" event.
    expect(showMock).toHaveBeenCalledOnce();
    expect(showMock.mock.calls[0][0]).toMatchObject({
      title: "a",
      body: "Agent is asking for your input.",
      tag: "omnigent:session:a",
    });
  });

  it("does not announce a prompt as new when its answer in flight is rolled back", () => {
    // The server keeps counting the prompt while the sidebar subtracts the answer.
    serverRowsOverride.rows = [conv("a", "running", 1)];
    setConversations([conv("a", "running", 1)]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([conv("a", "running", 0)]);
    rerender();

    // The POST failed or the hold expired, so the prompt shows again.
    setConversations([conv("a", "running", 1)]);
    rerender();

    expect(showMock).not.toHaveBeenCalled();
  });

  it("does not notify on a fresh load with already-pending elicitations", () => {
    setConversations([conv("a", "running", 2)]);
    renderHook(() => useIdleNotifications());
    expect(showMock).not.toHaveBeenCalled();
  });

  it("fires a single toast when a turn ends and an elicitation arrives together", async () => {
    setConversations([conv("a", "running", 0)]);
    const { rerender } = renderHook(() => useIdleNotifications());

    // Same tick: status running -> idle AND elicitation 0 -> 1. "Needs
    // response" wins and fires immediately; the same-tick turn-end is deferred
    // and then dropped (the session is awaiting input, not quietly finishing),
    // so there's exactly one toast.
    setConversations([conv("a", "idle", 1)]);
    rerender();

    expect(showMock).toHaveBeenCalledOnce();
    expect(showMock.mock.calls[0][0]).toMatchObject({
      body: "Agent is asking for your input.",
    });

    // Settling confirms the deferred turn-end was cancelled — still one toast.
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });
});

describe("useIdleNotifications background-work hold", () => {
  function withBackground(conversation: Conversation, running = true): Conversation {
    return { ...conversation, background_work_running: running };
  }

  it("holds the turn-end until background work ends, then notifies once", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([withBackground(conv("a", "running"))]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([withBackground(conv("a", "idle"))]);
    rerender();
    await settle();
    // A later tick with the work still running keeps it held.
    setConversations([withBackground(conv("a", "idle"))]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();

    setConversations([withBackground(conv("a", "idle"), false)]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
    expect(showMock.mock.calls[0][0]).toMatchObject({ title: "a", tag: "omnigent:session:a" });

    setConversations([withBackground(conv("a", "idle"), false)]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it("holds an always-mode alert for the focused session until background work ends", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    setWindowFocused(true);
    installNotificationPreload();
    getNotificationMode.mockResolvedValue("always");
    setConversations([withBackground({ ...conv("a", "running"), updated_at: 60 })]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));
    await flushPreview();

    setConversations([withBackground({ ...conv("a", "idle"), updated_at: 100 })]);
    rerender();
    act(() => markConversationSeen("a", 100));
    await settle();
    expect(showMock).not.toHaveBeenCalled();

    setConversations([withBackground({ ...conv("a", "idle"), updated_at: 100 }, false)]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it("delivers held turn-ends when the setting is turned off", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([withBackground(conv("a", "running"))]);
    const { rerender } = renderHook(() => useIdleNotifications());
    const idle = [withBackground(conv("a", "idle"))];
    serverRowsOverride.rows = idle;
    setConversations(idle);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();

    // Only the setting changes: no new list or server rows land.
    act(() => {
      writeHoldNotificationsForBackgroundWork(false);
    });
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it("holds a turn-end whose background work starts during the settle window", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([conv("a", "idle")]);
    rerender();
    setConversations([withBackground(conv("a", "idle"))]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();

    setConversations([withBackground(conv("a", "idle"), false)]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it("holds a turn-end whose background work starts while its preview loads", async () => {
    let resolvePreview: (text: string) => void = () => {};
    fetchPreviewMock.mockReturnValueOnce(
      new Promise<string>((resolve) => {
        resolvePreview = resolve;
      }),
    );
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(fetchPreviewMock).toHaveBeenCalledWith("a");

    setConversations([withBackground(conv("a", "idle"))]);
    rerender();
    await act(async () => {
      resolvePreview("Started the worker.");
      await Promise.resolve();
    });
    expect(showMock).not.toHaveBeenCalled();

    setConversations([withBackground(conv("a", "idle"), false)]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it.each([
    { markedRead: true, priorBaseline: true },
    { markedRead: false, priorBaseline: true },
    { markedRead: true, priorBaseline: false },
  ])(
    "notifies a held turn-end only if it was not marked read elsewhere (%o)",
    async ({ markedRead, priorBaseline }) => {
      writeHoldNotificationsForBackgroundWork(true);
      // Without a prior baseline (never opened here) the held turn shows no unread dot.
      if (priorBaseline) markConversationSeen("a", 50);
      setConversations([withBackground({ ...conv("a", "running"), updated_at: 60 })]);
      const { rerender } = renderHook(() => useIdleNotifications());
      setConversations([withBackground({ ...conv("a", "idle"), updated_at: 100 })]);
      rerender();
      await settle();

      // Read from the sidebar or another device while the work runs.
      if (markedRead) act(() => markConversationSeen("a", 100));
      setConversations([withBackground({ ...conv("a", "idle"), updated_at: 100 }, false)]);
      rerender();
      await settle();
      expect(showMock).toHaveBeenCalledTimes(markedRead ? 0 : 1);
    },
  );

  it("drops a held turn-end when the session resumes, so only the next turn notifies", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([withBackground(conv("a", "running"))]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([withBackground(conv("a", "idle"))]);
    rerender();
    setConversations([conv("a", "running")]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();

    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it("drops a held turn-end when the runner goes offline", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([withBackground(conv("a", "running"))]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([withBackground(conv("a", "idle"))]);
    rerender();
    // The server clears an offline runner's background flag.
    setConversations([{ ...conv("a", "idle"), runner_online: false }]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });

  it.each([
    ["archived", (row: Conversation) => [{ ...row, archived: true }]],
    ["removed", () => []],
  ] as const)("drops a held turn-end whose session is %s before the work ends", async (_, hide) => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([withBackground(conv("a", "running"))]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([withBackground(conv("a", "idle"))]);
    rerender();
    setConversations(hide(withBackground(conv("a", "idle"))));
    rerender();
    // Restored with its background work finished.
    setConversations([withBackground(conv("a", "idle"), false)]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });

  it.each(["opening it", "refocusing the window on it"] as const)(
    "drops a held turn-end the viewer reads by %s before the work ends",
    async (how) => {
      writeHoldNotificationsForBackgroundWork(true);
      setConversations([withBackground(conv("a", "running"))]);
      const initialActive = how === "opening it" ? undefined : "a";
      const { rerender } = renderHook(({ active }) => useIdleNotifications(active), {
        initialProps: { active: initialActive as string | undefined },
      });
      const idle = [withBackground(conv("a", "idle"))];
      serverRowsOverride.rows = idle;
      setConversations(idle);
      rerender({ active: initialActive });
      await settle();

      setWindowFocused(true);
      act(() => {
        window.dispatchEvent(new Event("focus"));
      });
      if (how === "opening it") rerender({ active: "a" });
      // The viewer leaves while the work still runs, then it ends.
      setWindowFocused(false);
      act(() => {
        window.dispatchEvent(new Event("blur"));
      });
      rerender({ active: undefined });
      setConversations([withBackground(conv("a", "idle"), false)]);
      rerender({ active: undefined });
      await settle();
      expect(showMock).not.toHaveBeenCalled();
    },
  );

  it("drops a held turn-end whose project is muted, even if unmuted before the work ends", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    const filed = (status: Conversation["status"], running = true) =>
      withBackground({ ...conv("a", status), project_id: "p" }, running);
    setConversations([filed("running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    const idle = [filed("idle")];
    serverRowsOverride.rows = idle;
    setConversations(idle);
    rerender();

    act(() => setMutedProjects([{ id: "p", name: "Factory", muted: true }], null));
    act(() => setMutedProjects([{ id: "p", name: "Factory", muted: false }], null));
    setConversations([filed("idle", false)]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });

  it("sends only the prompt when a held turn ends with a question", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([withBackground(conv("a", "running"))]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([withBackground(conv("a", "idle", 1))]);
    rerender();
    expect(showMock).toHaveBeenCalledOnce();

    // The question stays unanswered while the background work ends.
    setConversations([withBackground(conv("a", "idle", 1), false)]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
    expect(showMock.mock.calls[0][0]).toMatchObject({ body: "Agent is asking for your input." });
  });

  it("still notifies prompts and failures while background work runs", async () => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([withBackground(conv("a", "idle")), withBackground(conv("b", "running"))]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([withBackground(conv("a", "idle", 1)), withBackground(conv("b", "failed"))]);
    rerender();
    expect(showMock).toHaveBeenCalledWith(
      expect.objectContaining({ title: "a", body: "Agent is asking for your input." }),
    );
    await settle();
    expect(showMock).toHaveBeenCalledWith(expect.objectContaining({ title: "b" }));
  });
});

describe("useIdleNotifications launch hand-over", () => {
  function launching(status: Conversation["status"], startup?: string): Conversation {
    return { ...conv("a", status), labels: startup ? { "omnigent.startup": startup } : {} };
  }

  it("stays quiet while a launch hands over its queued input, then notifies when that turn ends", async () => {
    setConversations([launching("running", "pending")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    // Another server replica lists the sandbox idle until the agent starts the input.
    setConversations([launching("idle", "ready")]);
    rerender();
    await settle();
    await settle();
    expect(showMock).not.toHaveBeenCalled();

    setConversations([launching("running")]);
    rerender();
    setConversations([launching("idle")]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it.each([
    ["the startup label clears", false],
    ["the server would have failed its unconfirmed input", true],
  ] as const)("notifies a held launch turn-end once %s", async (_, unconfirmed) => {
    setConversations([launching("running", "pending")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([launching("idle", "ready")]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();

    if (unconfirmed) {
      act(() => vi.advanceTimersByTime(10 * 60_000));
    } else {
      setConversations([launching("idle")]);
      rerender();
    }
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it("times each hand-over's lapse from its own hold", async () => {
    setConversations([launching("running", "pending")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([launching("idle", "ready")]);
    rerender();
    setConversations([launching("idle")]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();

    // The session leaves the list, then hands over another input a minute later.
    setConversations([]);
    rerender();
    act(() => vi.advanceTimersByTime(50_000));
    setConversations([launching("running", "pending")]);
    rerender();
    setConversations([launching("idle", "ready")]);
    rerender();
    act(() => vi.advanceTimersByTime(10 * 60_000 - 60_000));
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it.each([
    ["a launch without a queued input is ready", "idle", undefined],
    ["a launch fails handing over its input", "failed", "ready"],
  ] as const)("notifies when %s, and when a later turn ends", async (_, status, startup) => {
    setConversations([launching("running", "pending")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));
    setConversations([launching(status, startup)]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();

    // The user views it, steps away and sends an ordinary message; a failed input keeps its label.
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    setConversations([launching(status, startup)]);
    rerender();
    act(() => {
      window.dispatchEvent(new Event("blur"));
    });
    setConversations([launching("running", startup)]);
    rerender();
    setConversations([launching("idle", startup)]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledTimes(2);
  });

  it.each(["held", "read while held", "listed on mount", "viewed"] as const)(
    "holds one turn-end per startup label, so a label a failed input keeps can't silence later turns (hand-over %s)",
    async (handOver) => {
      const handingOver = { ...launching("idle", "ready"), updated_at: 100 };
      setWindowFocused(handOver === "viewed");
      setConversations([
        handOver === "listed on mount"
          ? handingOver
          : { ...launching("running", "pending"), updated_at: 60 },
      ]);
      const { rerender } = renderHook(({ active }) => useIdleNotifications(active), {
        initialProps: { active: handOver === "viewed" ? "a" : undefined },
      });
      setConversations([handingOver]);
      rerender({ active: handOver === "viewed" ? "a" : undefined });
      // Reading the session drops its held turn-end before the input's turn starts.
      if (handOver === "read while held") act(() => markConversationSeen("a", 100));
      setConversations([{ ...launching("running", "ready"), updated_at: 100 }]);
      rerender({ active: undefined });
      setConversations([{ ...launching("idle", "ready"), updated_at: 200 }]);
      rerender({ active: undefined });
      await settle();
      expect(showMock).toHaveBeenCalledOnce();
    },
  );
});

describe("useIdleNotifications offline-runner suppression", () => {
  it("does NOT notify a transition on a session whose runner is offline (stale reconciliation)", async () => {
    // A dead-runner session flipping running -> failed is the server
    // reconciling stale state, not a real completion — the phantom beep. It
    // must not sound. (Default focus is blurred, so only the runner filter
    // is in play here.)
    setConversations([{ ...conv("a", "running"), runner_online: false }]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([{ ...conv("a", "failed"), runner_online: false }]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });

  it("DOES notify a turn end on a session with a live runner", async () => {
    setConversations([{ ...conv("a", "running"), runner_online: true }]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([{ ...conv("a", "idle"), runner_online: true }]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it("does NOT notify a new elicitation on a session whose runner is offline", () => {
    setConversations([{ ...conv("a", "running", 0), runner_online: false }]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([{ ...conv("a", "running", 1), runner_online: false }]);
    rerender();
    expect(showMock).not.toHaveBeenCalled();
  });
});

describe("useIdleNotifications re-notification dedup (one beep until viewed)", () => {
  it("does not re-beep a session that finishes again before the user has viewed it", async () => {
    // First finish while away -> one beep.
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
    showMock.mockClear();

    // Runs and finishes again, still unviewed -> no second beep. (This is the
    // async multi-agent case: launch turn-end + report-back turn-end = one beep.)
    setConversations([conv("a", "running")]);
    rerender();
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });

  it("beeps again after the user views the session between finishes", async () => {
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
    showMock.mockClear();

    // User views 'a' (focused + active) -> clears the "already beeped" mark.
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });
    setConversations([conv("a", "idle")]);
    rerender();

    // They step away and 'a' finishes a fresh turn -> beeps again.
    act(() => {
      window.dispatchEvent(new Event("blur"));
    });
    setConversations([conv("a", "running")]);
    rerender();
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });
});

describe("useIdleNotifications active-view suppression", () => {
  it("still suppresses the focused active conversation when native mode loads as when-away", async () => {
    setWindowFocused(true);
    installNotificationPreload();
    getNotificationMode.mockResolvedValue("when-away");
    setConversations([conv("a", "running"), conv("b", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));
    await flushPreview();

    setConversations([conv("a", "idle"), conv("b", "idle")]);
    rerender();
    await settle();

    expect(showMock).toHaveBeenCalledOnce();
    expect(showMock.mock.calls[0][0]).toMatchObject({ title: "b" });
  });

  it("applies a preference change made after the startup read", async () => {
    setWindowFocused(true);
    installNotificationPreload();
    getNotificationMode.mockResolvedValue("always");
    setConversations([conv("a", "running"), conv("b", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));
    await flushPreview();

    act(() => notificationModeChanged?.("when-away"));
    setConversations([conv("a", "idle"), conv("b", "idle")]);
    rerender();
    await settle();

    expect(showMock).toHaveBeenCalledOnce();
    expect(showMock.mock.calls[0][0]).toMatchObject({ title: "b" });
  });

  it("keeps an elicitation raised while the native mode is loading", async () => {
    setWindowFocused(true);
    installNotificationPreload();
    let resolveMode!: (mode: "when-away" | "always") => void;
    getNotificationMode.mockReturnValue(
      new Promise((resolve) => {
        resolveMode = resolve;
      }),
    );
    setConversations([conv("a", "running", 0)]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));

    setConversations([conv("a", "running", 1)]);
    rerender();
    await act(async () => {
      resolveMode("always");
      await Promise.resolve();
    });

    expect(showMock).toHaveBeenCalledOnce();
  });

  it("preserves a focused completion until the native notification mode loads", async () => {
    setWindowFocused(true);
    installNotificationPreload();
    let resolveMode!: (mode: "when-away" | "always") => void;
    getNotificationMode.mockReturnValue(
      new Promise((resolve) => {
        resolveMode = resolve;
      }),
    );
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));

    setConversations([conv("a", "idle")]);
    rerender();
    await act(async () => {
      resolveMode("always");
      await Promise.resolve();
    });
    await settle();

    expect(showMock).toHaveBeenCalledOnce();
  });

  it("keeps a newer native mode event when the initial getter resolves later", async () => {
    setWindowFocused(true);
    installNotificationPreload();
    let resolveMode!: (mode: "when-away" | "always") => void;
    getNotificationMode.mockReturnValue(
      new Promise((resolve) => {
        resolveMode = resolve;
      }),
    );
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));

    act(() => notificationModeChanged?.("always"));
    await act(async () => {
      resolveMode("when-away");
      await Promise.resolve();
    });
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();

    expect(showMock).toHaveBeenCalledOnce();
  });

  it("notifies a focused active conversation when native mode is always", async () => {
    setWindowFocused(true);
    installNotificationPreload();
    getNotificationMode.mockResolvedValue("always");
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));
    await flushPreview();

    setConversations([conv("a", "idle")]);
    rerender();
    await settle();

    expect(showMock).toHaveBeenCalledOnce();
  });

  it("does NOT notify a turn end for the conversation actively viewed (focused + active)", () => {
    setWindowFocused(true);
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));

    setConversations([conv("a", "idle")]);
    rerender();
    // Window focused AND viewing 'a' -> the user is looking at it; suppress.
    expect(showMock).not.toHaveBeenCalled();
  });

  it("DOES notify a turn end for a non-active conversation even when focused", async () => {
    setWindowFocused(true);
    setConversations([conv("a", "running"), conv("b", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));

    // 'b' finishes while the user is focused on 'a' -> still notify for 'b'.
    setConversations([conv("a", "running"), conv("b", "idle")]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
    expect(showMock.mock.calls[0][0]).toMatchObject({ title: "b" });
  });

  it("DOES notify the open conversation when the window is blurred", async () => {
    setWindowFocused(false);
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));

    // Viewing 'a' but window blurred -> the user isn't looking, so notify.
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).toHaveBeenCalledOnce();
  });

  it("suppresses the active session via a focus event even when document.hasFocus() misreports", async () => {
    // Reproduces the Electron quirk: document.hasFocus() reports the focused
    // window as unfocused. A real `focus` event is the source of truth and must
    // still suppress the actively-viewed session.
    setWindowFocused(false); // hasFocus() lies -> false, seeding the ref false
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));

    // The window is genuinely focused; the focus event says so.
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });

    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });

  it("suppresses the active session while the user is typing in it (keydown), despite hasFocus() misreporting", async () => {
    // "I am looking or typing on it": a keystroke means our window is focused,
    // so the chat being typed in must not ping even if hasFocus() says false.
    setWindowFocused(false);
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications("a"));

    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "h" }));
    });

    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    expect(showMock).not.toHaveBeenCalled();
  });
});

describe("useIdleNotifications badge (native shell)", () => {
  beforeEach(() => {
    installNotificationPreload();
  });

  /**
   * Conversation with an unseen-activity baseline: the user last had it
   * open at t=50 (persisted via the real `markConversationSeen`) and the
   * session has activity at t=100 — exactly the state that lights the
   * sidebar's unread dot.
   */
  function unseenConv(id: string, status: Conversation["status"] = "idle"): Conversation {
    markConversationSeen(id, 50);
    return { ...conv(id, status), updated_at: 100 };
  }

  it("counts already-unread sessions on the first data tick (no live transition)", () => {
    // The session finished while the app was closed: its activity postdates
    // the persisted last-seen baseline, but THIS window never observed the
    // running -> idle transition. The badge must still count it — this is
    // the core fix (the old transition-based badge read 0 here).
    setConversations([unseenConv("a")]);
    renderHook(() => useIdleNotifications());

    expect(setBadgeMock).toHaveBeenCalledWith(1, expect.objectContaining({ navigatePath: "/c/a" }));
  });

  it("sends 0 on the first computation when nothing is unread", () => {
    // The Electron main process keeps a per-window badge count that
    // survives reloads. The first computation must send even when the
    // count is 0, or a pre-reload badge sticks stale forever.
    setConversations([conv("a", "idle")]);
    renderHook(() => useIdleNotifications());

    expect(setBadgeMock).toHaveBeenCalledWith(0);
  });

  it("sends nothing while the conversations query is still loading", () => {
    useConvMock.mockReturnValue({ data: undefined } as ReturnType<typeof useConversations>);
    const { rerender } = renderHook(() => useIdleNotifications());
    // No data yet -> no badge computation (a transient 0 would flicker a
    // legitimate pre-reload badge before the list arrives).
    expect(setBadgeMock).not.toHaveBeenCalled();

    setConversations([unseenConv("a")]);
    rerender();
    // First resolved fetch computes and sends the real count.
    expect(setBadgeMock).toHaveBeenCalledWith(1, expect.objectContaining({ navigatePath: "/c/a" }));
  });

  it("counts sessions awaiting input (pending elicitations)", () => {
    // Awaiting-input sessions badge even without an unseen baseline: the
    // agent is blocked on the user, which the sidebar flags too.
    setConversations([conv("a", "running", 1)]);
    renderHook(() => useIdleNotifications());

    expect(setBadgeMock).toHaveBeenCalledWith(1, expect.objectContaining({ navigatePath: "/c/a" }));
  });

  it("updates the badge when a watched session's turn ends", () => {
    markConversationSeen("a", 50);
    // Still running: updated_at past the baseline doesn't count yet
    // (isConversationUnseen ignores running sessions).
    setConversations([{ ...conv("a", "running"), updated_at: 100 }]);
    const { rerender } = renderHook(() => useIdleNotifications());
    expect(setBadgeMock).toHaveBeenLastCalledWith(0);

    setConversations([{ ...conv("a", "idle"), updated_at: 100 }]);
    rerender();
    // The turn ended -> the session is now unseen -> badge 1.
    expect(setBadgeMock).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ navigatePath: "/c/a" }),
    );
  });

  it("counts a session held for background work once that work ends", () => {
    writeHoldNotificationsForBackgroundWork(true);
    setConversations([{ ...unseenConv("a"), background_work_running: true }]);
    const { rerender } = renderHook(() => useIdleNotifications());
    expect(setBadgeMock).toHaveBeenLastCalledWith(0);

    setConversations([{ ...unseenConv("a"), background_work_running: false }]);
    rerender();
    expect(setBadgeMock).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ navigatePath: "/c/a" }),
    );
  });

  it("recounts when the background-work setting changes, with no row update", () => {
    setConversations([{ ...unseenConv("a"), background_work_running: true }]);
    renderHook(() => useIdleNotifications());
    expect(setBadgeMock).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ navigatePath: "/c/a" }),
    );

    act(() => {
      writeHoldNotificationsForBackgroundWork(true);
    });
    expect(setBadgeMock).toHaveBeenLastCalledWith(0);
  });

  it("recounts when only a project mute changes, with no row update", () => {
    // Stable rows, as the real list serves them between polls.
    const rows = [{ ...unseenConv("a"), project_id: "p" }];
    serverRowsOverride.rows = rows;
    setConversations(rows);
    renderHook(() => useIdleNotifications());
    expect(setBadgeMock).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ navigatePath: "/c/a" }),
    );

    act(() => setMutedProjects([{ id: "p", name: "Factory", muted: true }], null));
    expect(setBadgeMock).toHaveBeenLastCalledWith(0);
    act(() => setMutedProjects([{ id: "p", name: "Factory", muted: false }], null));
    expect(setBadgeMock).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ navigatePath: "/c/a" }),
    );
  });

  it("does not resend an unchanged count", () => {
    setConversations([unseenConv("a")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    expect(setBadgeMock).toHaveBeenCalledWith(1, expect.objectContaining({ navigatePath: "/c/a" }));
    setBadgeMock.mockClear();

    // Same unread state on the next tick (fresh data object, same content)
    // -> the lastSent gate suppresses a redundant IPC send.
    setConversations([unseenConv("a")]);
    rerender();
    expect(setBadgeMock).not.toHaveBeenCalled();
  });

  it("clears a session from the badge once it's marked seen", () => {
    setConversations([unseenConv("a")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    expect(setBadgeMock).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ navigatePath: "/c/a" }),
    );

    // The user viewed the session (ChatPage's useMarkConversationSeen
    // advances the baseline past updated_at); the next data tick must drop
    // it from the count.
    markConversationSeen("a", 200);
    setConversations([{ ...conv("a", "idle"), updated_at: 100 }]);
    rerender();
    expect(setBadgeMock).toHaveBeenLastCalledWith(0);
  });

  it("updates the native badge for reads and unread marks from another client without a data tick", async () => {
    onTestFinished(() => {
      setBadgeMock.mockResolvedValue(undefined);
    });
    const nativeBridge = await vi.importActual<typeof NativeBridge>("@/lib/nativeBridge");
    setBadgeMock.mockImplementation(nativeBridge.setBadgeCount);
    let deliveredBadge: number | undefined;
    Object.assign(installNotificationPreload(), {
      setBadgeCount: (count: number) => {
        deliveredBadge = count;
      },
    });
    seedReadState([{ id: "a", viewer_last_seen: 50, viewer_read_state_revision: 1 }]);
    setConversations([{ ...conv("a", "idle"), updated_at: 100 }]);
    renderHook(() => useIdleNotifications());
    expect(deliveredBadge).toBe(1);

    act(() =>
      seedReadState([
        { id: "a", viewer_last_seen: 200, viewer_unread: false, viewer_read_state_revision: 2 },
      ]),
    );
    expect(deliveredBadge).toBe(0);

    act(() =>
      seedReadState([
        { id: "a", viewer_last_seen: 99, viewer_unread: true, viewer_read_state_revision: 3 },
      ]),
    );
    expect(deliveredBadge).toBe(1);
  });

  it("suppresses the actively-viewed session while the window is focused", () => {
    setWindowFocused(true);
    // 'a' is unseen by the baseline, but the user is looking right at it.
    setConversations([unseenConv("a")]);
    renderHook(() => useIdleNotifications("a"));

    expect(setBadgeMock).toHaveBeenCalledWith(0);
  });

  it("counts the open session when the window is blurred", () => {
    setWindowFocused(false);
    setConversations([unseenConv("a")]);
    renderHook(() => useIdleNotifications("a"));

    // Viewing 'a' but blurred -> the user isn't looking, so it counts.
    expect(setBadgeMock).toHaveBeenCalledWith(1, expect.objectContaining({ navigatePath: "/c/a" }));
  });

  it("clears the badge when the window regains focus on the open conversation", () => {
    setWindowFocused(false);
    setConversations([unseenConv("a")]);
    renderHook(() => useIdleNotifications("a"));
    // Precondition: 'a' is unread (badge 1).
    expect(setBadgeMock).toHaveBeenLastCalledWith(
      1,
      expect.objectContaining({ navigatePath: "/c/a" }),
    );
    setBadgeMock.mockClear();

    // User refocuses the window while 'a' is the active conversation.
    setWindowFocused(true);
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });

    // Focusing on the open conversation marks it read -> badge clears to 0.
    expect(setBadgeMock).toHaveBeenCalledWith(0);
  });

  it("keeps other unread sessions when focusing clears only the active one", () => {
    setWindowFocused(false);
    setConversations([unseenConv("a"), unseenConv("b")]);
    renderHook(() => useIdleNotifications("a"));
    // Both unread (finished, none awaiting) -> badge 2, routed to the list.
    expect(setBadgeMock).toHaveBeenLastCalledWith(
      2,
      expect.objectContaining({ navigatePath: "/?sidebar=open" }),
    );
    setBadgeMock.mockClear();

    setWindowFocused(true);
    act(() => {
      window.dispatchEvent(new Event("focus"));
    });

    // Focusing on 'a' suppresses only 'a'; 'b' remains unread -> badge 1.
    expect(setBadgeMock).toHaveBeenCalledWith(1, expect.objectContaining({ navigatePath: "/c/b" }));
  });

  it("makes the single-session badge actionable + descriptive", () => {
    // The one waiting session becomes a tap-to-open, labelled notification —
    // not a dead "1 pending" toast.
    setConversations([unseenConv("a")]);
    renderHook(() => useIdleNotifications());

    // Title stays unset (shell -> app name) so it doesn't clone the per-session
    // toast; the body names the session.
    expect(setBadgeMock).toHaveBeenCalledWith(1, {
      navigatePath: "/c/a",
      body: "a needs your attention",
    });
  });

  it("routes a multi-session badge to the session list when none await input", () => {
    // Both merely finished (unseen activity, no pending prompt) -> the inbox
    // would read "Nothing waiting on you", so route to the session list;
    // ?sidebar=open makes phone-width shells actually show it.
    setConversations([unseenConv("a"), unseenConv("b")]);
    renderHook(() => useIdleNotifications());

    expect(setBadgeMock).toHaveBeenCalledWith(2, {
      navigatePath: "/?sidebar=open",
      body: "2 sessions need your attention",
    });
  });

  it("routes a multi-session badge to the inbox when a session awaits input", () => {
    // 'a' has a pending prompt, so /inbox will actually list something.
    setConversations([conv("a", "running", 1), unseenConv("b")]);
    renderHook(() => useIdleNotifications());

    expect(setBadgeMock).toHaveBeenCalledWith(2, {
      navigatePath: "/inbox",
      body: "2 sessions need your attention",
    });
  });
});

describe("useIdleNotifications gating", () => {
  it("does not notify when web permission is not granted (browser)", () => {
    Reflect.deleteProperty(window, "omnigentDesktop");
    getPermMock.mockReturnValue("default");
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    setConversations([conv("a", "idle")]);
    rerender();
    // No grant in a plain browser -> no toast.
    expect(showMock).not.toHaveBeenCalled();
  });

  it("notifies under the desktop shell even when web permission is not granted", async () => {
    installNotificationPreload();
    getPermMock.mockReturnValue("default");
    setConversations([conv("a", "running")]);
    const { rerender } = renderHook(() => useIdleNotifications());
    await flushPreview();
    setConversations([conv("a", "idle")]);
    rerender();
    await settle();
    // Native shell manages permission downstream, so the web grant gate is
    // bypassed and the toast still fires.
    expect(showMock).toHaveBeenCalledOnce();
  });
});

describe("useIdleNotifications lazy permission request", () => {
  it("requests permission on the first user gesture when permission is default", () => {
    getPermMock.mockReturnValue("default");
    renderHook(() => useIdleNotifications());

    act(() => {
      window.dispatchEvent(new Event("pointerdown"));
    });
    expect(requestPermMock).toHaveBeenCalledOnce();
  });

  it("does not request permission when already granted or denied", () => {
    getPermMock.mockReturnValue("granted");
    renderHook(() => useIdleNotifications());
    act(() => {
      window.dispatchEvent(new Event("pointerdown"));
    });
    expect(requestPermMock).not.toHaveBeenCalled();
  });
});

it("cancels a deferred notification when its scope leaves the loaded rows", async () => {
  setConversations([conv("shared", "running")]);
  const { rerender } = renderHook(() => useIdleNotifications());
  setConversations([conv("shared", "idle")]);
  rerender();
  setConversations([]);
  rerender();
  await settle();
  expect(showMock).not.toHaveBeenCalled();
  expect(fetchPreviewMock).not.toHaveBeenCalled();
  expect(setBadgeMock).toHaveBeenLastCalledWith(0);
});
