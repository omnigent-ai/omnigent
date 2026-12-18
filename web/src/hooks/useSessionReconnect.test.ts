import type * as SessionsApiModule from "@/lib/sessionsApi";
import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";

import { fetchHosts } from "@/hooks/useHosts";
import type { Host } from "@/hooks/useHosts";
import type * as UseRunnerHealthModule from "@/hooks/useRunnerHealth";
import { publishHostHealth, refreshRunnerHealth } from "@/hooks/useRunnerHealth";
import type { SessionLiveness } from "@/hooks/useRunnerHealth";
import { readArcaHostId, writeArcaHostId } from "@/lib/arcaHost";
import {
  connectArcaHost,
  controlHost,
  getHostIdentity,
  isElectronShell,
  supportsArcaConnect,
} from "@/lib/nativeBridge";
import type { ArcaConnectResult, HostActionResult, HostIdentity } from "@/lib/nativeBridge";
import {
  SANDBOX_RESUME_OFFLINE_POLLS,
  SANDBOX_RESUME_QUIET_LIMIT_MS,
  SANDBOX_RESUME_TIMED_OUT,
  SANDBOX_RESUME_TOTAL_LIMIT_MS,
} from "@/lib/sandboxResume";
import { retrySession } from "@/lib/sessionsApi";
import type { PostEventResponse } from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import {
  resetSandboxResumes,
  resumeSandbox,
  SANDBOX_RESUME_TICK_MS,
  useSandboxResumeStore,
} from "@/store/sandboxResume";
import { useSandboxStarting, useSessionReconnect } from "./useSessionReconnect";

// The session's host liveness, as the health poll reports it.
const hostHealth = vi.hoisted(() => ({ online: false as boolean | null | undefined }));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionHostOnline: () => hostHealth.online,
}));
vi.mock("@/hooks/useHosts", () => ({ fetchHosts: vi.fn() }));
const healthPollListeners = vi.hoisted(
  () => new Set<(liveness: Map<string, SessionLiveness>, scheduled: boolean) => void>(),
);
vi.mock("@/hooks/useRunnerHealth", async (importOriginal) => ({
  ...(await importOriginal<typeof UseRunnerHealthModule>()),
  onRunnerHealthPolled: (
    listener: (liveness: Map<string, SessionLiveness>, scheduled: boolean) => void,
  ) => {
    healthPollListeners.add(listener);
    return () => healthPollListeners.delete(listener);
  },
  refreshRunnerHealth: vi.fn(),
}));
vi.mock("@/lib/nativeBridge", () => ({
  connectArcaHost: vi.fn(),
  controlHost: vi.fn(),
  getHostIdentity: vi.fn(),
  isElectronShell: vi.fn(),
  supportsArcaConnect: vi.fn(),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  retrySession: vi.fn(),
}));
vi.mock("sonner", () => ({
  toast: { loading: vi.fn(() => "progress"), success: vi.fn(), error: vi.fn(), dismiss: vi.fn() },
}));

const localSession = { sessionId: "session", hostId: "this-mac", isOwner: true };
const asleepSandbox = {
  sessionId: "session",
  hostId: "arclet-host",
  hostResumable: true,
  isOwner: false,
};

function hostRow(hostId: string, status: Host["status"]): Host {
  return { host_id: hostId, name: hostId, owner: "e2e", status };
}

/** Finishes `count` `/health` polls that report `sessionId`'s host as `hostOnline`. */
function finishHealthPolls(
  count: number,
  {
    hostOnline = false,
    sessionId = "session",
    scheduled = true,
  }: { hostOnline?: boolean | null; sessionId?: string; scheduled?: boolean } = {},
) {
  const liveness = new Map([
    [sessionId, { runner_online: false, host_online: hostOnline, host_version: null }],
  ]);
  for (let poll = 0; poll < count; poll += 1) {
    act(() => {
      for (const listener of [...healthPollListeners]) listener(liveness, scheduled);
    });
  }
}

const resumePhase = (sessionId: string) =>
  useSandboxResumeStore.getState().bySession[sessionId]?.phase;

// Every request a test leaves unanswered is settled after it.
const unsettled = new Set<() => void>();

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((done, fail) => {
    resolve = (value) => {
      unsettled.delete(settle);
      done(value);
    };
    reject = (error) => {
      unsettled.delete(settle);
      fail(error);
    };
  });
  promise.catch(() => {});
  const settle = () => reject(new Error("test ended"));
  unsettled.add(settle);
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(isElectronShell).mockReturnValue(true);
  vi.mocked(supportsArcaConnect).mockReturnValue(true);
  vi.mocked(getHostIdentity).mockResolvedValue({ cliInstalled: true, hostId: "this-mac" });
  vi.mocked(controlHost).mockResolvedValue({ ok: true });
  vi.mocked(connectArcaHost).mockResolvedValue({ ok: true });
  vi.mocked(fetchHosts).mockResolvedValue([hostRow("arca-host", "online")]);
  writeArcaHostId(null);
  hostHealth.online = false;
  useChatStore.setState({ conversationId: null, sandboxStatus: null });
  conversationRegistry.clear();
});
afterEach(async () => {
  cleanup();
  writeArcaHostId(null);
  for (const settle of [...unsettled]) settle();
  resetSandboxResumes();
});

describe("useSessionReconnect", () => {
  it("starts the local host on the first action without opening the dialog", async () => {
    const pending = deferred<HostActionResult>();
    vi.mocked(controlHost).mockReturnValue(pending.promise);
    const { result } = renderHook(() => useSessionReconnect(localSession));

    let reconnect!: Promise<void>;
    await act(async () => {
      reconnect = result.current.reconnect();
    });
    expect(controlHost).toHaveBeenCalledExactlyOnceWith("start");
    expect(result.current.dialogOpen).toBe(false);
    expect(result.current.localReconnect?.reconnecting).toBe(true);
    expect(toast.loading).toHaveBeenCalledWith("Reconnecting this machine…");
    expect(toast.success).not.toHaveBeenCalled();

    await act(async () => {
      pending.resolve({ ok: true });
      await reconnect;
    });
    expect(result.current.dialogOpen).toBe(false);
    expect(result.current.localReconnect?.reconnecting).toBe(false);
    expect(toast.success).toHaveBeenCalledWith("This machine is back online.");
    expect(toast.dismiss).toHaveBeenCalledWith("progress");
  });

  it("ignores repeated clicks during both identity lookup and host startup", async () => {
    const identity = deferred<HostIdentity>();
    const start = deferred<HostActionResult>();
    vi.mocked(getHostIdentity).mockReturnValue(identity.promise);
    vi.mocked(controlHost).mockReturnValue(start.promise);
    const { result } = renderHook(() => useSessionReconnect(localSession));
    let first!: Promise<void>;
    await act(async () => {
      first = result.current.reconnect();
      await result.current.reconnect();
    });
    expect(getHostIdentity).toHaveBeenCalledOnce();
    await act(async () => {
      identity.resolve({ cliInstalled: true, hostId: "this-mac" });
    });
    await act(async () => {
      await result.current.reconnect();
    });
    expect(controlHost).toHaveBeenCalledOnce();
    await act(async () => {
      start.resolve({ ok: true });
      await first;
    });
  });

  it.each([
    { label: "another machine", identity: { cliInstalled: true, hostId: "other" } },
    { label: "missing CLI", identity: { cliInstalled: false, hostId: "this-mac" } },
    { label: "missing identity", identity: null },
  ])("opens the fallback for $label without starting a host", async ({ identity }) => {
    vi.mocked(getHostIdentity).mockResolvedValue(identity);
    const { result } = renderHook(() => useSessionReconnect(localSession));
    await act(async () => {
      await result.current.reconnect();
    });
    expect(result.current.dialogOpen).toBe(true);
    expect(result.current.localReconnect).toBeUndefined();
    expect(controlHost).not.toHaveBeenCalled();
  });

  it("starts the remembered Arca host on the first action without querying this machine", async () => {
    writeArcaHostId("arca-host");
    const pending = deferred<ArcaConnectResult>();
    vi.mocked(connectArcaHost).mockReturnValue(pending.promise);
    const { result } = renderHook(() =>
      useSessionReconnect({ ...localSession, hostId: "arca-host" }),
    );

    let reconnect!: Promise<void>;
    await act(async () => {
      reconnect = result.current.reconnect();
    });
    expect(connectArcaHost).toHaveBeenCalledOnce();
    expect(result.current.dialogOpen).toBe(false);
    expect(result.current.arcaReconnect?.reconnecting).toBe(true);
    expect(toast.loading).toHaveBeenCalledWith("Reconnecting Arca…");
    expect(toast.success).not.toHaveBeenCalled();
    expect(getHostIdentity).not.toHaveBeenCalled();
    expect(controlHost).not.toHaveBeenCalled();

    await act(async () => {
      pending.resolve({ ok: true });
      await reconnect;
    });
    expect(result.current.dialogOpen).toBe(false);
    expect(result.current.arcaReconnect?.reconnecting).toBe(false);
    expect(toast.success).toHaveBeenCalledWith("Arca is back online.");
    expect(toast.dismiss).toHaveBeenCalledWith("progress");
  });

  it("reports an Arca host that was already running as already online", async () => {
    writeArcaHostId("arca-host");
    vi.mocked(connectArcaHost).mockResolvedValue({ ok: true, alreadyRunning: true });
    const { result } = renderHook(() =>
      useSessionReconnect({ ...localSession, hostId: "arca-host" }),
    );

    await act(async () => {
      await result.current.reconnect();
    });

    expect(result.current.dialogOpen).toBe(false);
    expect(toast.success).toHaveBeenCalledExactlyOnceWith("Arca is already online.");
  });

  it("ignores repeated reconnect actions while Arca starts", async () => {
    writeArcaHostId("arca-host");
    const pending = deferred<ArcaConnectResult>();
    vi.mocked(connectArcaHost).mockReturnValue(pending.promise);
    const { result } = renderHook(() =>
      useSessionReconnect({ ...localSession, hostId: "arca-host" }),
    );
    let first!: Promise<void>;
    await act(async () => {
      first = result.current.reconnect();
    });

    await act(async () => {
      await result.current.reconnect();
      result.current.arcaReconnect?.onReconnect();
    });
    expect(connectArcaHost).toHaveBeenCalledOnce();

    await act(async () => {
      pending.resolve({ ok: true });
      await first;
    });
    expect(toast.success).toHaveBeenCalledOnce();
  });

  it.each([null, "previous-arca-host"])(
    "starts a CLI-seeded Arca host when the remembered host is %s",
    async (rememberedHostId) => {
      writeArcaHostId(rememberedHostId);
      const { result } = renderHook(() =>
        useSessionReconnect({ ...localSession, hostId: "arca-host", hostName: "e2e's arca" }),
      );

      await act(async () => {
        await result.current.reconnect();
      });

      expect(connectArcaHost).toHaveBeenCalledOnce();
      expect(result.current.dialogOpen).toBe(false);
      expect(getHostIdentity).not.toHaveBeenCalled();
      expect(controlHost).not.toHaveBeenCalled();
      expect(toast.success).toHaveBeenCalledWith("Arca is back online.");
    },
  );

  it("reports success and remembers the host when Arca comes back as the session's host", async () => {
    writeArcaHostId(null);
    vi.mocked(connectArcaHost).mockResolvedValue({
      ok: true,
      identity: { serverUrl: "https://example.test", hostId: "arca-host" },
    });
    const { result } = renderHook(() =>
      useSessionReconnect({ ...localSession, hostId: "arca-host", hostName: "e2e's arca" }),
    );

    await act(async () => {
      await result.current.reconnect();
    });

    expect(result.current.dialogOpen).toBe(false);
    expect(toast.success).toHaveBeenCalledExactlyOnceWith("Arca is back online.");
    expect(readArcaHostId()).toBe("arca-host");
  });

  it.each([
    { label: "started, identity read", alreadyRunning: false, identityHostId: "current-arca-host" },
    { label: "running, identity read", alreadyRunning: true, identityHostId: "current-arca-host" },
    { label: "running, identity unreadable", alreadyRunning: true, identityHostId: null },
  ])(
    "keeps the dialog open when Arca comes back as a different host ($label)",
    async ({ alreadyRunning, identityHostId }) => {
      writeArcaHostId("previous-arca-host");
      vi.mocked(connectArcaHost).mockResolvedValue({
        ok: true,
        alreadyRunning,
        ...(identityHostId === null
          ? {}
          : { identity: { serverUrl: "https://example.test", hostId: identityHostId } }),
      });
      vi.mocked(fetchHosts).mockResolvedValue([
        hostRow("arca-host", "offline"),
        hostRow("current-arca-host", "online"),
      ]);
      const { result } = renderHook(() =>
        useSessionReconnect({ ...localSession, hostId: "arca-host", hostName: "e2e's arca" }),
      );

      await act(async () => {
        await result.current.reconnect();
      });

      expect(connectArcaHost).toHaveBeenCalledOnce();
      expect(result.current.dialogOpen).toBe(true);
      expect(result.current.arcaReconnect?.error).toMatch(/different host.*Switch host/);
      expect(result.current.arcaReconnect?.reconnecting).toBe(false);
      expect(toast.success).not.toHaveBeenCalled();
      expect(toast.dismiss).toHaveBeenCalledWith("progress");
      expect(readArcaHostId()).toBe(identityHostId ?? "previous-arca-host");
    },
  );

  it("keeps the dialog open when it can't check the session's host", async () => {
    writeArcaHostId("arca-host");
    vi.mocked(fetchHosts).mockRejectedValue(new Error("503 Service Unavailable"));
    const { result } = renderHook(() =>
      useSessionReconnect({ ...localSession, hostId: "arca-host" }),
    );

    await act(async () => {
      await result.current.reconnect();
    });

    expect(result.current.dialogOpen).toBe(true);
    expect(result.current.arcaReconnect?.error).toBe(
      "Couldn't check whether this session's host is back online. Try again.",
    );
    expect(result.current.arcaReconnect?.reconnecting).toBe(false);
    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.dismiss).toHaveBeenCalledWith("progress");
  });

  it.each([
    { label: "the remembered Arca host", props: { hostId: "arca-host" }, expected: true },
    {
      label: "an Isaac-named Arca host",
      props: { hostId: "box", hostName: "e2e's arca" },
      expected: true,
    },
    {
      label: "another remote host",
      props: { hostId: "devbox", hostName: "arca-devbox" },
      expected: false,
    },
    {
      label: "a non-owner",
      props: { hostId: "arca-host", isOwner: false },
      expected: false,
    },
    { label: "the browser", props: { hostId: "arca-host" }, desktop: false, expected: false },
    {
      label: "a desktop without the Arca connect",
      props: { hostId: "arca-host" },
      arcaConnect: false,
      expected: false,
    },
  ])(
    "reports whether reconnecting runs the desktop's Arca connect for $label",
    ({ props, desktop = true, arcaConnect = true, expected }) => {
      writeArcaHostId("arca-host");
      vi.mocked(isElectronShell).mockReturnValue(desktop);
      vi.mocked(supportsArcaConnect).mockReturnValue(desktop && arcaConnect);
      const { result } = renderHook(() => useSessionReconnect({ ...localSession, ...props }));
      expect(result.current.reconnectsArca).toBe(expected);
    },
  );

  it("does not treat another remote host as Arca", async () => {
    const { result } = renderHook(() =>
      useSessionReconnect({ ...localSession, hostId: "devbox", hostName: "arca-devbox" }),
    );

    await act(async () => {
      await result.current.reconnect();
    });

    expect(connectArcaHost).not.toHaveBeenCalled();
    expect(controlHost).not.toHaveBeenCalled();
    expect(result.current.dialogOpen).toBe(true);
    expect(result.current.arcaReconnect).toBeUndefined();
  });

  it.each([
    { label: "browser", desktop: false, isOwner: true },
    { label: "non-owner", desktop: true, isOwner: false },
  ])("leaves a $label on the dialog without starting Arca", async ({ desktop, isOwner }) => {
    vi.mocked(isElectronShell).mockReturnValue(desktop);
    const { result } = renderHook(() =>
      useSessionReconnect({
        ...localSession,
        hostId: "arca-host",
        hostName: "e2e's arca",
        isOwner,
      }),
    );

    await act(async () => {
      await result.current.reconnect();
    });

    expect(connectArcaHost).not.toHaveBeenCalled();
    expect(result.current.dialogOpen).toBe(true);
    expect(result.current.arcaReconnect).toBeUndefined();
  });

  it.each([
    { result: { ok: false, canceled: true }, expectedError: null },
    { result: { ok: false, shownInConsole: true }, expectedError: null },
    { result: { ok: false, error: "Arca failed" }, expectedError: "Arca failed" },
  ])("opens the reconnect dialog after an Arca non-success: $result", async (testCase) => {
    writeArcaHostId("arca-host");
    vi.mocked(connectArcaHost).mockResolvedValue(testCase.result);
    const { result } = renderHook(() =>
      useSessionReconnect({ ...localSession, hostId: "arca-host" }),
    );
    await act(async () => {
      await result.current.reconnect();
    });

    expect(connectArcaHost).toHaveBeenCalledOnce();
    expect(result.current.dialogOpen).toBe(true);
    expect(result.current.arcaReconnect?.reconnecting).toBe(false);
    expect(result.current.arcaReconnect?.error).toBe(testCase.expectedError);
    expect(toast.dismiss).toHaveBeenCalledWith("progress");
  });

  it("lets the dialog retry a failed Arca reconnect", async () => {
    writeArcaHostId("arca-host");
    vi.mocked(connectArcaHost).mockResolvedValueOnce({ ok: false, error: "Arca failed" });
    const { result } = renderHook(() =>
      useSessionReconnect({ ...localSession, hostId: "arca-host" }),
    );
    await act(async () => {
      await result.current.reconnect();
    });
    expect(result.current.dialogOpen).toBe(true);
    expect(result.current.arcaReconnect?.error).toBe("Arca failed");

    await act(async () => {
      result.current.arcaReconnect?.onReconnect();
    });
    expect(connectArcaHost).toHaveBeenCalledTimes(2);
    expect(result.current.dialogOpen).toBe(false);
    expect(result.current.arcaReconnect?.error).toBeNull();
    expect(toast.success).toHaveBeenCalledOnce();
  });

  it("clears Arca progress and ignores its result after navigating to another session", async () => {
    writeArcaHostId("arca-host");
    const pending = deferred<ArcaConnectResult>();
    vi.mocked(connectArcaHost).mockReturnValue(pending.promise);
    const { result, rerender } = renderHook(useSessionReconnect, {
      initialProps: { ...localSession, hostId: "arca-host" },
    });
    let reconnect!: Promise<void>;
    await act(async () => {
      reconnect = result.current.reconnect();
    });
    rerender({ ...localSession, sessionId: "other-session", hostId: "other-host" });
    expect(toast.dismiss).toHaveBeenCalledWith("progress");

    await act(async () => {
      pending.resolve({ ok: false, error: "Old failure" });
      await reconnect;
    });
    expect(result.current.dialogOpen).toBe(false);
    expect(result.current.arcaReconnect).toBeUndefined();
    expect(toast.success).not.toHaveBeenCalled();
  });

  it("ignores the host check after navigating to another session", async () => {
    writeArcaHostId("arca-host");
    const hosts = deferred<Host[]>();
    vi.mocked(fetchHosts).mockReturnValue(hosts.promise);
    const { result, rerender } = renderHook(useSessionReconnect, {
      initialProps: { ...localSession, hostId: "arca-host" },
    });
    let reconnect!: Promise<void>;
    await act(async () => {
      reconnect = result.current.reconnect();
    });
    expect(fetchHosts).toHaveBeenCalledOnce();
    rerender({ ...localSession, sessionId: "other-session", hostId: "other-host" });

    await act(async () => {
      hosts.resolve([hostRow("arca-host", "offline")]);
      await reconnect;
    });
    expect(result.current.dialogOpen).toBe(false);
    expect(result.current.arcaReconnect).toBeUndefined();
    expect(toast.success).not.toHaveBeenCalled();
  });

  it.each([
    { queued: false, recovered: true, recovery: "runner_relaunched" },
    { queued: false, recovered: false, recovery: "already_connected" },
  ] satisfies PostEventResponse[])(
    "wakes an asleep sandbox through its shared resume for an editor in a browser with no toast: $recovery",
    async (response) => {
      vi.mocked(isElectronShell).mockReturnValue(false);
      const pending = deferred<PostEventResponse>();
      vi.mocked(retrySession).mockReturnValue(pending.promise);
      const { result, rerender } = renderHook(useSessionReconnect, { initialProps: asleepSandbox });
      expect(result.current.sandboxStarting).toBe(false);

      let reconnect!: Promise<void>;
      await act(async () => {
        reconnect = result.current.reconnect();
        void result.current.reconnect();
      });
      expect(retrySession).toHaveBeenCalledExactlyOnceWith("session");
      // Every Resume surface reads this resume, so they all show it.
      expect(resumePhase("session")).toBe("requesting");
      expect(result.current.sandboxStarting).toBe(true);
      expect(result.current.dialogOpen).toBe(false);
      expect(getHostIdentity).not.toHaveBeenCalled();
      expect(connectArcaHost).not.toHaveBeenCalled();

      await act(async () => {
        pending.resolve(response);
        await reconnect;
      });
      // Liveness hasn't caught up yet: still starting, with a re-poll requested.
      expect(result.current.sandboxStarting).toBe(true);
      expect(refreshRunnerHealth).toHaveBeenCalledOnce();

      hostHealth.online = true;
      rerender(asleepSandbox);
      expect(result.current.sandboxStarting).toBe(false);
      expect(toast.loading).not.toHaveBeenCalled();
      expect(toast.success).not.toHaveBeenCalled();
      expect(toast.error).not.toHaveBeenCalled();
      expect(result.current.dialogOpen).toBe(false);
    },
  );

  it.each([
    ["Reconnect host", "resolves"],
    ["Reconnect host", "rejects"],
    ["a view action", "resolves"],
    ["a view action", "rejects"],
  ] as const)(
    "sends one wake when %s wakes first and the other joins, and its answer %s once",
    async (first, outcome) => {
      const pending = deferred<PostEventResponse>();
      vi.mocked(retrySession).mockReturnValue(pending.promise);
      const { result } = renderHook(useSessionReconnect, { initialProps: asleepSandbox });
      const reconnectHost = () => result.current.reconnect();
      // A file link, the Files tab, ⌘K or a Resume notice resumes the sandbox the same way.
      const viewAction = () => resumeSandbox("session");
      let both!: Promise<unknown>;
      await act(async () => {
        both =
          first === "Reconnect host"
            ? Promise.all([reconnectHost(), viewAction()])
            : Promise.all([viewAction(), reconnectHost()]);
      });
      expect(retrySession).toHaveBeenCalledExactlyOnceWith("session");
      expect(result.current.sandboxStarting).toBe(true);

      await act(async () => {
        if (outcome === "resolves") pending.resolve({ queued: false, recovered: true });
        else pending.reject(new Error("managed host wake timed out"));
        await both;
      });
      expect(retrySession).toHaveBeenCalledOnce();
      if (outcome === "resolves") {
        expect(resumePhase("session")).toBe("awaiting_online");
        expect(toast.error).not.toHaveBeenCalled();
      } else {
        expect(result.current.sandboxStarting).toBe(false);
        expect(toast.error).toHaveBeenCalledExactlyOnceWith(
          "Couldn't resume the sandbox: managed host wake timed out",
          expect.objectContaining({ action: expect.objectContaining({ label: "Retry" }) }),
        );
      }
    },
  );

  it("shows why a sandbox wake failed, with Retry, and lets the next action retry it", async () => {
    vi.mocked(retrySession).mockRejectedValueOnce(new Error("managed host wake timed out"));
    vi.mocked(retrySession).mockResolvedValueOnce({ queued: false, recovered: true });
    const { result } = renderHook(useSessionReconnect, { initialProps: asleepSandbox });
    await act(async () => {
      await result.current.reconnect();
    });
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      "Couldn't resume the sandbox: managed host wake timed out",
      expect.objectContaining({ action: expect.objectContaining({ label: "Retry" }) }),
    );
    expect(resumePhase("session")).toBe("failed");
    expect(result.current.sandboxStarting).toBe(false);
    expect(refreshRunnerHealth).not.toHaveBeenCalled();
    expect(result.current.dialogOpen).toBe(false);

    await act(async () => {
      await result.current.reconnect();
    });
    expect(retrySession).toHaveBeenCalledTimes(2);
    expect(result.current.sandboxStarting).toBe(true);
    expect(toast.loading).not.toHaveBeenCalled();
  });

  it("ends a wake whose answer never comes on the shared time limit, even once its view unmounts", async () => {
    vi.useFakeTimers();
    try {
      vi.mocked(retrySession).mockReturnValueOnce(deferred<PostEventResponse>().promise);
      const first = renderHook(useSessionReconnect, { initialProps: asleepSandbox });
      await act(async () => {
        void first.result.current.reconnect();
      });
      first.unmount();
      // The resume outlives the view that started it; a later view joins it.
      const { result } = renderHook(useSessionReconnect, { initialProps: asleepSandbox });
      expect(result.current.sandboxStarting).toBe(true);
      await act(async () => {
        void result.current.reconnect();
      });
      expect(retrySession).toHaveBeenCalledOnce();

      act(() => vi.advanceTimersByTime(SANDBOX_RESUME_TOTAL_LIMIT_MS));
      expect(result.current.sandboxStarting).toBe(false);
      expect(toast.error).toHaveBeenCalledExactlyOnceWith(
        SANDBOX_RESUME_TIMED_OUT,
        expect.objectContaining({ action: expect.objectContaining({ label: "Retry" }) }),
      );

      // The unanswered request doesn't capture the next wake.
      vi.mocked(retrySession).mockResolvedValue({ queued: false, recovered: true });
      await act(async () => {
        await result.current.reconnect();
      });
      expect(retrySession).toHaveBeenCalledTimes(2);
      expect(result.current.sandboxStarting).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  const timedOut = { stage: "failed", error: "Sandbox launch timed out" } as const;
  const approve = { stage: "action_required", details: "Approve the sandbox in Arclet" } as const;

  it.each([
    [
      "fails it with the launch's reason",
      timedOut,
      "The sandbox couldn't start: Sandbox launch timed out",
    ],
    ["ends it quietly when it waits on the user", approve, null],
  ] as const)("follows the launch past an earlier stop, and %s", async (_ending, stop, failure) => {
    useChatStore.setState({ conversationId: "session", sandboxStatus: stop });
    vi.mocked(retrySession).mockResolvedValue({ queued: false, recovered: true });
    const { result } = renderHook(useSessionReconnect, { initialProps: asleepSandbox });
    await act(async () => {
      await result.current.reconnect();
    });
    // A snapshot rebuilding the stop from before the click doesn't end the wake.
    act(() => useChatStore.setState({ sandboxStatus: { ...stop } }));
    expect(result.current.sandboxStarting).toBe(true);

    act(() => useChatStore.setState({ sandboxStatus: { stage: "provisioning" } }));
    act(() => useChatStore.setState({ sandboxStatus: stop }));
    expect(result.current.sandboxStarting).toBe(false);
    if (failure === null) expect(toast.error).not.toHaveBeenCalled();
    else expect(toast.error).toHaveBeenCalledExactlyOnceWith(failure, expect.anything());
  });

  it("says so when scheduled health polls keep reporting a woken sandbox offline", async () => {
    const pending = deferred<PostEventResponse>();
    vi.mocked(retrySession).mockReturnValue(pending.promise);
    const { result } = renderHook(useSessionReconnect, { initialProps: asleepSandbox });
    let reconnect!: Promise<void>;
    await act(async () => {
      reconnect = result.current.reconnect();
    });
    // The count starts when the server answers, not at the click.
    finishHealthPolls(SANDBOX_RESUME_OFFLINE_POLLS);
    await act(async () => {
      pending.resolve({ queued: false, recovered: true });
      await reconnect;
    });
    // Another session's polls, and extra polls from a refresh or a dialog, don't count.
    finishHealthPolls(SANDBOX_RESUME_OFFLINE_POLLS, { sessionId: "other-session" });
    finishHealthPolls(SANDBOX_RESUME_OFFLINE_POLLS, { scheduled: false });
    finishHealthPolls(SANDBOX_RESUME_OFFLINE_POLLS - 1, { hostOnline: null });
    expect(result.current.sandboxStarting).toBe(true);
    expect(toast.error).not.toHaveBeenCalled();
    finishHealthPolls(1);
    expect(result.current.sandboxStarting).toBe(false);
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      SANDBOX_RESUME_TIMED_OUT,
      expect.objectContaining({ action: expect.objectContaining({ label: "Retry" }) }),
    );

    // Retrying after the timeout gets its own full count.
    await act(async () => {
      await result.current.reconnect();
    });
    expect(retrySession).toHaveBeenCalledTimes(2);
    finishHealthPolls(SANDBOX_RESUME_OFFLINE_POLLS - 1);
    expect(result.current.sandboxStarting).toBe(true);
    finishHealthPolls(1);
    expect(toast.error).toHaveBeenCalledTimes(2);
  });

  it.each(["the app's host map sees its host online", "nothing sees its host again"] as const)(
    "ends a wake quietly once the user opens another session and %s",
    async (ending) => {
      vi.useFakeTimers();
      try {
        vi.mocked(retrySession).mockResolvedValue({ queued: false, recovered: true });
        const { result, rerender } = renderHook(useSessionReconnect, {
          initialProps: asleepSandbox,
        });
        await act(async () => {
          await result.current.reconnect();
        });
        rerender({ ...asleepSandbox, sessionId: "other-session", hostId: "other-host" });
        if (ending === "the app's host map sees its host online") {
          act(() => publishHostHealth(new Map([["session", true]])));
          expect(resumePhase("session")).toBeUndefined();
          expect(useSandboxResumeStore.getState().resumedAt.session).toBeTypeOf("number");
        }
        // No view shows it now, so neither polls nor the clock can call it offline.
        finishHealthPolls(SANDBOX_RESUME_OFFLINE_POLLS);
        act(() => vi.advanceTimersByTime(SANDBOX_RESUME_QUIET_LIMIT_MS + SANDBOX_RESUME_TICK_MS));
        expect(resumePhase("session")).toBeUndefined();
        expect(toast.error).not.toHaveBeenCalled();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("keeps a wake running when the user opens another session, and shows it on return", async () => {
    const pending = deferred<PostEventResponse>();
    vi.mocked(retrySession).mockReturnValue(pending.promise);
    const { result, rerender } = renderHook(useSessionReconnect, { initialProps: asleepSandbox });
    await act(async () => {
      void result.current.reconnect();
    });
    rerender({ ...asleepSandbox, sessionId: "other-session", hostId: "other-host" });
    expect(result.current.sandboxStarting).toBe(false);

    await act(async () => {
      pending.resolve({ queued: false, recovered: true });
    });
    expect(resumePhase("session")).toBe("awaiting_online");
    rerender(asleepSandbox);
    expect(result.current.sandboxStarting).toBe(true);
    await act(async () => {
      await result.current.reconnect();
    });
    expect(retrySession).toHaveBeenCalledOnce();
  });

  it("counts a launch the server reports in progress as starting", () => {
    useChatStore.setState({ conversationId: "session", sandboxStatus: { stage: "provisioning" } });
    const { result, rerender } = renderHook(() => useSandboxStarting("session"));
    // A wake from before a session switch, another tab, or a sent message.
    expect(result.current).toBe(true);
    act(() => useChatStore.setState({ sandboxStatus: { stage: "failed", error: "x" } }));
    rerender();
    expect(result.current).toBe(false);
  });

  it("shows a resume another surface started as starting, in panels and the host dot", async () => {
    vi.mocked(retrySession).mockReturnValue(deferred<PostEventResponse>().promise);
    const { result } = renderHook(() => ({
      reconnect: useSessionReconnect(asleepSandbox),
      starting: useSandboxStarting("session"),
      other: useSandboxStarting("other-session"),
    }));
    expect(result.current.starting).toBe(false);
    // A file link, the Files tab or ⌘K.
    await act(async () => {
      void resumeSandbox("session");
    });
    expect(result.current.starting).toBe(true);
    expect(result.current.reconnect.sandboxStarting).toBe(true);
    expect(result.current.other).toBe(false);
  });
  it.each([
    { label: "browser", desktop: false, hostId: "this-mac", isOwner: true },
    { label: "non-owner", desktop: true, hostId: "this-mac", isOwner: false },
    { label: "unbound session", desktop: true, hostId: null, isOwner: true },
  ])("uses the dialog for a $label without querying the desktop", async ({ desktop, ...props }) => {
    vi.mocked(isElectronShell).mockReturnValue(desktop);
    const { result } = renderHook(() => useSessionReconnect({ ...localSession, ...props }));
    await act(async () => {
      await result.current.reconnect();
    });
    expect(result.current.dialogOpen).toBe(true);
    expect(getHostIdentity).not.toHaveBeenCalled();
    expect(controlHost).not.toHaveBeenCalled();
  });

  it.each([
    { failure: { ok: false, authError: true }, message: /finish signing in/i },
    { failure: { ok: false }, message: /Try again or run the command/ },
    { failure: { ok: false, error: "Connection timed out" }, message: /Connection timed out/ },
  ])(
    "opens recovery on failure and lets a retry succeed: $failure",
    async ({ failure, message }) => {
      vi.mocked(controlHost).mockResolvedValueOnce(failure);
      const { result } = renderHook(() => useSessionReconnect(localSession));
      await act(async () => {
        await result.current.reconnect();
      });
      expect(result.current.dialogOpen).toBe(true);
      expect(result.current.localReconnect?.error).toMatch(message);
      expect(toast.success).not.toHaveBeenCalled();
      await act(async () => {
        await result.current.reconnect();
      });
      expect(result.current.dialogOpen).toBe(false);
      expect(result.current.localReconnect?.error).toBeNull();
      expect(controlHost).toHaveBeenCalledTimes(2);
      expect(toast.success).toHaveBeenCalledOnce();
    },
  );

  it("rechecks the machine identity before retrying", async () => {
    vi.mocked(controlHost).mockResolvedValue({ ok: false });
    const { result } = renderHook(() => useSessionReconnect(localSession));
    await act(async () => {
      await result.current.reconnect();
    });
    vi.mocked(getHostIdentity).mockResolvedValue({ cliInstalled: true, hostId: "new-host-id" });
    await act(async () => {
      await result.current.reconnect();
    });
    expect(controlHost).toHaveBeenCalledOnce();
    expect(result.current.localReconnect).toBeUndefined();
    expect(result.current.dialogOpen).toBe(true);
  });

  it("does not start a host after navigating away during identity lookup", async () => {
    const identity = deferred<HostIdentity>();
    vi.mocked(getHostIdentity).mockReturnValue(identity.promise);
    const { result, rerender } = renderHook(useSessionReconnect, { initialProps: localSession });
    let reconnect!: Promise<void>;
    await act(async () => {
      reconnect = result.current.reconnect();
    });
    rerender({ ...localSession, sessionId: "other-session" });
    await act(async () => {
      identity.resolve({ cliInstalled: true, hostId: "this-mac" });
      await reconnect;
    });
    expect(controlHost).not.toHaveBeenCalled();
    expect(result.current.dialogOpen).toBe(false);
  });

  it("opens another host's recovery while the previous session is still reconnecting", async () => {
    const start = deferred<HostActionResult>();
    vi.mocked(controlHost).mockReturnValue(start.promise);
    const { result, rerender } = renderHook(useSessionReconnect, { initialProps: localSession });
    let first!: Promise<void>;
    await act(async () => {
      first = result.current.reconnect();
    });

    rerender({ ...localSession, sessionId: "other-session", hostId: "other-host" });
    expect(toast.dismiss).toHaveBeenCalledWith("progress");
    await act(async () => {
      await result.current.reconnect();
    });
    expect(result.current.dialogOpen).toBe(true);
    expect(result.current.localReconnect).toBeUndefined();
    expect(controlHost).toHaveBeenCalledOnce();

    await act(async () => {
      start.resolve({ ok: true });
      await first;
    });
    expect(result.current.dialogOpen).toBe(true);
    expect(toast.success).not.toHaveBeenCalled();
  });

  it("does not let an old reconnect clear a newer session's progress or lock", async () => {
    const oldStart = deferred<HostActionResult>();
    const newStart = deferred<HostActionResult>();
    vi.mocked(controlHost)
      .mockReturnValueOnce(oldStart.promise)
      .mockReturnValueOnce(newStart.promise);
    vi.mocked(toast.loading)
      .mockReturnValueOnce("old-progress")
      .mockReturnValueOnce("new-progress");
    const { result, rerender } = renderHook(useSessionReconnect, { initialProps: localSession });
    let first!: Promise<void>;
    let second!: Promise<void>;
    await act(async () => {
      first = result.current.reconnect();
    });
    rerender({ ...localSession, sessionId: "other-session" });
    await act(async () => {
      second = result.current.reconnect();
    });
    expect(controlHost).toHaveBeenCalledTimes(2);
    expect(toast.dismiss).toHaveBeenCalledExactlyOnceWith("old-progress");

    await act(async () => {
      oldStart.resolve({ ok: false, error: "Old failure" });
      await first;
      await result.current.reconnect();
    });
    expect(controlHost).toHaveBeenCalledTimes(2);
    expect(result.current.localReconnect?.reconnecting).toBe(true);
    expect(result.current.localReconnect?.error).toBeNull();
    expect(result.current.dialogOpen).toBe(false);
    expect(toast.dismiss).not.toHaveBeenCalledWith("new-progress");

    await act(async () => {
      newStart.resolve({ ok: true });
      await second;
    });
    expect(result.current.localReconnect?.reconnecting).toBe(false);
    expect(toast.dismiss).toHaveBeenCalledWith("new-progress");
    expect(toast.success).toHaveBeenCalledOnce();
  });
});
