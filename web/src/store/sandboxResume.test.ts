import type * as SessionsApiModule from "@/lib/sessionsApi";
import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";

import type * as UseRunnerHealthModule from "@/hooks/useRunnerHealth";
import { POLL_INTERVAL_MS, refreshRunnerHealth, useRunnerHealth } from "@/hooks/useRunnerHealth";
import {
  SANDBOX_RESUME_OFFLINE_POLLS,
  SANDBOX_RESUME_QUIET_LIMIT_MS,
  SANDBOX_RESUME_TIMED_OUT,
  SANDBOX_RESUME_TOTAL_LIMIT_MS,
} from "@/lib/sandboxResume";
import { retrySession, type PostEventResponse } from "@/lib/sessionsApi";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";

import {
  observeSandboxHostHealth,
  observeSandboxLaunch,
  resetSandboxResumes,
  resumeSandbox,
  resumeSandboxOrThrow,
  SANDBOX_RESUME_TICK_MS,
  useSandboxResumeObserver,
  useSandboxResumeStore,
} from "./sandboxResume";

// Spreads the real module: the chat store reads its other exports at import.
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  retrySession: vi.fn(),
}));
// The real `/health` poller runs; only the store's call to refresh it is a spy.
vi.mock("@/hooks/useRunnerHealth", async (importOriginal) => ({
  ...(await importOriginal<typeof UseRunnerHealthModule>()),
  refreshRunnerHealth: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { error: vi.fn(), dismiss: vi.fn() } }));

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const recovered: PostEventResponse = { queued: false, recovered: true };
const phase = (sessionId: string) => useSandboxResumeStore.getState().bySession[sessionId]?.phase;
/**
 * The app's real `/health` poller for each session in `hosts`, answering with its host's
 * reading; `undefined` leaves the session out of the answer. Its first poll runs at once and
 * later ones on the interval.
 */
function pollHostHealth(hosts: Record<string, boolean | null | undefined>): void {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        sessions: Object.fromEntries(
          Object.entries(hosts)
            .filter(([, online]) => online !== undefined)
            .map(([id, online]) => [id, { runner_online: false, host_online: online }]),
        ),
      }),
    })),
  );
  const polled = Object.keys(hosts).map((id) => ({ id }));
  renderHook(() => useRunnerHealth(polled));
}

/** Let the poll interval run `count` more polls. */
async function nextPolls(count: number): Promise<void> {
  await act(() => vi.advanceTimersByTimeAsync(count * POLL_INTERVAL_MS));
}

/** A mounted view reporting `sessionId`'s host and launch, as every Resume surface has. */
const watch = (sessionId: string) => renderHook(() => useSandboxResumeObserver(sessionId));

beforeEach(() => {
  vi.mocked(retrySession).mockResolvedValue(recovered);
  useChatStore.setState({ conversationId: null, sandboxStatus: null });
});

afterEach(() => {
  resetSandboxResumes();
  conversationRegistry.clear();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe("resumeSandbox", () => {
  it("resumes once for every surface, and ends when the host reads online", async () => {
    const pending = deferred<PostEventResponse>();
    vi.mocked(retrySession).mockReturnValue(pending.promise);
    const fromBadge = resumeSandbox("s1");
    let terminalSettled = false;
    const fromTerminal = resumeSandbox("s1").then(() => {
      terminalSettled = true;
    });
    expect(phase("s1")).toBe("requesting");
    expect(retrySession).toHaveBeenCalledOnce();
    // A joining surface waits for the request's own answer.
    await Promise.resolve();
    expect(terminalSettled).toBe(false);

    pending.resolve(recovered);
    await Promise.all([fromBadge, fromTerminal]);
    expect(terminalSettled).toBe(true);
    expect(phase("s1")).toBe("awaiting_online");
    expect(refreshRunnerHealth).toHaveBeenCalledOnce();

    observeSandboxHostHealth(new Map([["s1", false]]));
    expect(phase("s1")).toBe("awaiting_online");
    observeSandboxHostHealth(new Map([["s1", true]]));
    expect(phase("s1")).toBeUndefined();
    expect(useSandboxResumeStore.getState().resumedAt.s1).toBeTypeOf("number");
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("keeps each session's resume separate", async () => {
    await resumeSandbox("s1");
    await resumeSandbox("s2");
    observeSandboxHostHealth(new Map([["s2", true]]));
    expect(phase("s1")).toBe("awaiting_online");
    expect(phase("s2")).toBeUndefined();
    expect(useSandboxResumeStore.getState().resumedAt.s1).toBeUndefined();
  });

  it("reports a failed request with Retry, which resumes again", async () => {
    watch("s1");
    vi.mocked(retrySession).mockRejectedValueOnce(new Error("managed host wake timed out"));
    await resumeSandbox("s1");
    const message = "Couldn't resume the sandbox: managed host wake timed out";
    expect(useSandboxResumeStore.getState().bySession.s1).toMatchObject({
      phase: "failed",
      message,
    });
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      message,
      expect.objectContaining({ action: expect.objectContaining({ label: "Retry" }) }),
    );
    expect(refreshRunnerHealth).not.toHaveBeenCalled();

    const retry = vi.mocked(toast.error).mock.calls[0]![1] as unknown as {
      action: { onClick: () => void };
    };
    retry.action.onClick();
    await vi.waitFor(() => expect(phase("s1")).toBe("awaiting_online"));
    expect(retrySession).toHaveBeenCalledTimes(2);
    expect(toast.dismiss).toHaveBeenCalledWith("sandbox-resume:s1");
  });

  it("rejects for a surface with its own error once the shared resume fails, with one toast", async () => {
    watch("s1");
    vi.mocked(retrySession).mockRejectedValueOnce(new Error("managed host wake timed out"));
    // The server's own words, for the surface's "Couldn't resume sandbox: …".
    await expect(resumeSandboxOrThrow("s1")).rejects.toThrow(/^managed host wake timed out$/);
    expect(toast.error).toHaveBeenCalledOnce();
    await expect(resumeSandboxOrThrow("s1")).resolves.toBeUndefined();
    expect(phase("s1")).toBe("awaiting_online");
  });

  it("fails on the open session's launch failure, ignoring the late answer", async () => {
    const pending = deferred<PostEventResponse>();
    vi.mocked(retrySession).mockReturnValue(pending.promise);
    useChatStore.setState({ conversationId: "s1", sandboxStatus: { stage: "provisioning" } });
    const resume = resumeSandbox("s1");
    observeSandboxLaunch("s1", { stage: "failed", error: "No capacity" });
    expect(useSandboxResumeStore.getState().bySession.s1).toMatchObject({
      phase: "failed",
      message: "The sandbox couldn't start: No capacity",
    });
    pending.resolve(recovered);
    await resume;
    expect(phase("s1")).toBe("failed");
    expect(refreshRunnerHealth).not.toHaveBeenCalled();
  });

  it("doesn't let a cleared attempt's late answer fail the next one", async () => {
    const first = deferred<PostEventResponse>();
    const second = deferred<PostEventResponse>();
    vi.mocked(retrySession).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    useChatStore.setState({ conversationId: "s1", sandboxStatus: null });
    const resumeA = resumeSandbox("s1");
    // A surface that joined A; B's progress mustn't read as A's success.
    const terminalA = expect(resumeSandboxOrThrow("s1")).rejects.toThrow("waiting for you");
    // The launch waits on the user, which clears A while its request is out.
    const approve = { stage: "action_required", details: "Approve it" } as const;
    useChatStore.setState({ sandboxStatus: approve });
    observeSandboxLaunch("s1", approve);
    expect(phase("s1")).toBeUndefined();
    const resumeB = resumeSandbox("s1");
    expect(phase("s1")).toBe("requesting");

    first.reject(new Error("late failure"));
    await resumeA;
    expect(phase("s1")).toBe("requesting");
    expect(toast.error).not.toHaveBeenCalled();
    second.resolve(recovered);
    await resumeB;
    expect(phase("s1")).toBe("awaiting_online");
    await terminalA;
  });

  it.each(["the request failed", "it timed out"] as const)(
    "tells panes to redial when the host comes online after %s",
    async (failure) => {
      vi.useFakeTimers();
      watch("s1");
      if (failure === "the request failed") {
        vi.mocked(retrySession).mockRejectedValueOnce(new Error("gateway timeout"));
        await resumeSandbox("s1");
      } else {
        await resumeSandbox("s1");
        vi.advanceTimersByTime(SANDBOX_RESUME_QUIET_LIMIT_MS);
      }
      expect(phase("s1")).toBe("failed");
      expect(useSandboxResumeStore.getState().resumedAt.s1).toBeUndefined();

      observeSandboxHostHealth(new Map([["s1", true]]));
      expect(phase("s1")).toBeUndefined();
      expect(useSandboxResumeStore.getState().resumedAt.s1).toBeTypeOf("number");
      // Only the one resume request; coming online doesn't send another.
      expect(retrySession).toHaveBeenCalledOnce();
    },
  );

  it("publishes nothing for a host online with no resume", () => {
    observeSandboxHostHealth(new Map([["s1", true]]));
    expect(useSandboxResumeStore.getState().resumedAt).toEqual({});
  });

  it("ignores a launch stage for a session with no resume", () => {
    observeSandboxLaunch("s1", { stage: "failed", error: "No capacity" });
    expect(phase("s1")).toBeUndefined();
  });

  it("times out on its own clock, without relying on health polls", async () => {
    vi.useFakeTimers();
    watch("s1");
    await resumeSandbox("s1");
    vi.advanceTimersByTime(SANDBOX_RESUME_QUIET_LIMIT_MS - SANDBOX_RESUME_TICK_MS);
    expect(phase("s1")).toBe("awaiting_online");
    vi.advanceTimersByTime(SANDBOX_RESUME_TICK_MS);
    expect(useSandboxResumeStore.getState().bySession.s1).toMatchObject({
      phase: "failed",
      message: SANDBOX_RESUME_TIMED_OUT,
    });
    expect(toast.error).toHaveBeenCalledOnce();
    // The clock stops once nothing is running.
    expect(vi.getTimerCount()).toBe(0);
  });

  it("ends a resume whose request never answers on its time limit, then asks again", async () => {
    vi.useFakeTimers();
    vi.mocked(retrySession).mockReturnValueOnce(new Promise(() => {}));
    // The resume outlives the view that started it; two later views watch it at once.
    const first = watch("s1");
    const terminal = resumeSandboxOrThrow("s1");
    first.unmount();
    const remaining = watch("s1");
    const closing = watch("s1");
    // Closing one leaves the session watched, so its time limit still toasts.
    closing.unmount();
    vi.advanceTimersByTime(SANDBOX_RESUME_TOTAL_LIMIT_MS);
    await expect(terminal).rejects.toThrow(SANDBOX_RESUME_TIMED_OUT);
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      SANDBOX_RESUME_TIMED_OUT,
      expect.anything(),
    );
    // The unanswered request doesn't capture the next resume.
    await resumeSandbox("s1");
    expect(retrySession).toHaveBeenCalledTimes(2);
    expect(phase("s1")).toBe("awaiting_online");
    // With no view left, the next time limit ends it quietly.
    remaining.unmount();
    vi.advanceTimersByTime(SANDBOX_RESUME_QUIET_LIMIT_MS + SANDBOX_RESUME_TICK_MS);
    expect(phase("s1")).toBeUndefined();
    expect(toast.error).toHaveBeenCalledOnce();
  });

  it("fails a watched resume after the scheduled polls find its host offline", async () => {
    vi.useFakeTimers();
    const hosts: Record<string, boolean | null | undefined> = { s1: false, s2: false };
    pollHostHealth(hosts);
    await act(() => vi.advanceTimersByTimeAsync(0));
    const pending = deferred<PostEventResponse>();
    vi.mocked(retrySession).mockReturnValueOnce(pending.promise);
    watch("s1");
    const resume = resumeSandbox("s1");
    // The count starts when the server answers, not at the click.
    await nextPolls(SANDBOX_RESUME_OFFLINE_POLLS);
    await act(async () => {
      pending.resolve(recovered);
      await resume;
    });
    // An unscheduled poll, such as the refresh right after the answer, doesn't count.
    const actual = await vi.importActual<typeof UseRunnerHealthModule>("@/hooks/useRunnerHealth");
    await act(async () => {
      actual.refreshRunnerHealth();
      await vi.advanceTimersByTimeAsync(0);
    });
    // A poll that reads only another session's host offline doesn't count for this one.
    hosts.s1 = undefined;
    await nextPolls(SANDBOX_RESUME_OFFLINE_POLLS);
    expect(phase("s1")).toBe("awaiting_online");
    // A host that reads unbound counts as offline too.
    hosts.s1 = null;
    await nextPolls(SANDBOX_RESUME_OFFLINE_POLLS - 1);
    expect(phase("s1")).toBe("awaiting_online");
    expect(toast.error).not.toHaveBeenCalled();
    await nextPolls(1);
    expect(useSandboxResumeStore.getState().bySession.s1).toMatchObject({
      phase: "failed",
      message: SANDBOX_RESUME_TIMED_OUT,
    });
    expect(toast.error).toHaveBeenCalledOnce();

    // A retry gets its own full count.
    await act(async () => {
      await resumeSandbox("s1");
    });
    await nextPolls(SANDBOX_RESUME_OFFLINE_POLLS - 1);
    expect(phase("s1")).toBe("awaiting_online");
    await nextPolls(1);
    expect(toast.error).toHaveBeenCalledTimes(2);
  });

  it("ends a resume no view watches quietly, without counting its polls", async () => {
    vi.useFakeTimers();
    pollHostHealth({ s1: false });
    // The user woke it from a view, then opened another session.
    const view = watch("s1");
    await act(async () => {
      await resumeSandbox("s1");
    });
    view.unmount();
    // Even while something still polls it, an unwatched resume's polls don't count.
    await nextPolls(SANDBOX_RESUME_OFFLINE_POLLS);
    expect(phase("s1")).toBe("awaiting_online");
    await act(() => vi.advanceTimersByTimeAsync(SANDBOX_RESUME_QUIET_LIMIT_MS));
    expect(phase("s1")).toBeUndefined();
    expect(useSandboxResumeStore.getState().resumedAt.s1).toBeUndefined();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("rejects a surface's resume with the time-out once its view left and the limit passed", async () => {
    vi.useFakeTimers();
    vi.mocked(retrySession).mockReturnValueOnce(new Promise(() => {}));
    const view = watch("s1");
    const terminal = expect(resumeSandboxOrThrow("s1")).rejects.toThrow(SANDBOX_RESUME_TIMED_OUT);
    view.unmount();
    vi.advanceTimersByTime(SANDBOX_RESUME_TOTAL_LIMIT_MS);
    await terminal;
    expect(toast.error).not.toHaveBeenCalled();
  });

  it("follows a session's own launch stage while the open chat switches to it and away", async () => {
    vi.mocked(retrySession).mockReturnValue(new Promise(() => {}));
    // s1, in a grid cell, failed to launch before; the user has s2 open.
    const oldStop = { stage: "failed", error: "No capacity" } as const;
    const s1 = conversationRegistry.acquire("s1");
    s1.setState({ sandboxStatus: oldStop });
    useChatStore.setState({ conversationId: "s2" });
    renderHook(() => useSandboxResumeObserver("s1"));
    act(() => void resumeSandbox("s1"));
    // Opening s1 shows its old stop in the chat store, which mustn't count as a new one.
    act(() => useChatStore.setState({ conversationId: "s1", sandboxStatus: { ...oldStop } }));
    act(() => useChatStore.setState({ conversationId: "s2" }));
    expect(phase("s1")).toBe("requesting");

    // A stop reported since the click ends it, with s1 no longer open.
    act(() => s1.setState({ sandboxStatus: { stage: "provisioning" } }));
    act(() => s1.setState({ sandboxStatus: { stage: "failed", error: "No capacity" } }));
    expect(useSandboxResumeStore.getState().bySession.s1).toMatchObject({
      phase: "failed",
      message: "The sandbox couldn't start: No capacity",
    });
  });
});
