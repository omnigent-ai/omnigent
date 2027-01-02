// `useRunnerHealth` is the socket-down FALLBACK poll for open-session
// liveness. The server's /health is the single authority (host-aware):
// every session passed in is sent to /health and reflects whatever
// runner_online + host_online the server returns. The client no longer
// infers offline from a missing runner_id; that older heuristic disagreed
// with the server and blocked resuming auto-resumable host-bound sessions
// whose runner was reaped.

import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useEffect } from "react";
import { initialServerInfo, resolveServerInfo } from "@/lib/capabilities";
import { startVisibleInterval } from "@/lib/visibleInterval";
import {
  type RunnerHealthInput,
  type SessionLiveness,
  onRunnerHealthPolled,
  refreshRunnerHealth,
  useRunnerHealth,
} from "./useRunnerHealth";

import * as nativeBridge from "@/lib/nativeBridge";

const fetchMock = vi.fn();
const pollUnsubscribes: (() => void)[] = [];

/** Subscribes to polls until the test ends, even if it fails first. */
function listenToPolls(
  listener: (liveness: Map<string, SessionLiveness>, scheduled: boolean) => void,
): () => void {
  const unsubscribe = onRunnerHealthPolled(listener);
  pollUnsubscribes.push(unsubscribe);
  return unsubscribe;
}

function input(id: string, runner_id: string | null = null): RunnerHealthInput {
  return { id, runner_id };
}

function mockHealth(
  body: Record<
    string,
    { runner_online: boolean; host_online?: boolean | null; host_version?: string | null }
  >,
) {
  return {
    ok: true,
    status: 200,
    json: async () => ({ sessions: body }),
  } as unknown as Response;
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  for (const unsubscribe of pollUnsubscribes.splice(0)) unsubscribe();
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

// A failed boot probe must release mounted pollers with the polling flag's default.
it("starts default-on polling after the boot info request fails", async () => {
  vi.useFakeTimers();
  let hidden = false;
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() =>
    hidden ? "hidden" : "visible",
  );
  let rejectInfo!: (error: Error) => void;
  const infoResponse = new Promise<Response>((_resolve, reject) => {
    rejectInfo = reject;
  });
  const requests: string[] = [];
  let bootPending = true;
  let serverReducedPolling = false;
  fetchMock.mockImplementation((url: string) => {
    requests.push(url);
    if (url === "/v1/info") {
      if (bootPending) return infoResponse;
      return Promise.resolve(
        Response.json({ features: { reduced_ui_polling: serverReducedPolling } }),
      );
    }
    if (url === "/interval") return Promise.resolve(Response.json({}));
    return Promise.resolve(mockHealth({ conv_boot: { runner_online: true } }));
  });
  const boot = resolveServerInfo();
  const sessions = [input("conv_boot")];
  renderHook(() => {
    useRunnerHealth(sessions);
    useEffect(() => startVisibleInterval(() => void fetch("/interval"), 30_000), []);
  });
  await act(async () => {
    rejectInfo(new Error("offline"));
    await boot;
    await initialServerInfo;
  });
  const counts = () => [
    requests.filter((url) => url.startsWith("/health?")).length,
    requests.filter((url) => url === "/interval").length,
  ];
  expect(counts()).toEqual([1, 0]);
  hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  await act(async () => {
    await vi.advanceTimersByTimeAsync(75_000);
  });
  expect(counts()).toEqual([1, 0]);
  hidden = false;
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  expect(counts()).toEqual([2, 1]);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(30_000);
  });
  expect(counts()).toEqual([5, 2]);
  expect(requests.filter((url) => url === "/v1/info")).toHaveLength(1);
  bootPending = false;
  // The same mounted pollers must also release and restore the hidden-tab pause live.
  for (const reduced of [false, true]) {
    serverReducedPolling = reduced;
    vi.setSystemTime(Date.now() + 300_001);
    // oxlint-disable-next-line no-await-in-loop
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await vi.advanceTimersByTimeAsync(1);
    });
    hidden = true;
    document.dispatchEvent(new Event("visibilitychange"));
    const before = counts();
    // oxlint-disable-next-line no-await-in-loop
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(counts().map((count, index) => count - before[index])).toEqual(
      reduced ? [0, 0] : [3, 1],
    );
    hidden = false;
  }
});

describe("useRunnerHealth", () => {
  it.each(["success", "failure"] as const)(
    "keeps the %s poll cadence when equivalent session inputs are rebuilt",
    async (outcome) => {
      vi.useFakeTimers();
      fetchMock.mockResolvedValue(
        outcome === "success"
          ? mockHealth({ conv_a: { runner_online: true }, conv_b: { runner_online: false } })
          : ({ ok: false, status: 503 } as Response),
      );
      const { result, rerender } = renderHook(({ sessions }) => useRunnerHealth(sessions), {
        initialProps: { sessions: [input("conv_b"), input("conv_a")] },
      });
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(result.current.size).toBe(outcome === "success" ? 2 : 0);
      expect(fetchMock).toHaveBeenCalledOnce();

      const intervalMs = outcome === "success" ? 10_000 : 20_000;
      await act(() => vi.advanceTimersByTimeAsync(intervalMs / 2));
      rerender({
        sessions: [input("conv_a", "runner_new"), input("conv_b"), input("conv_a")],
      });
      expect(fetchMock).toHaveBeenCalledOnce();

      await act(() => vi.advanceTimersByTimeAsync(intervalMs / 2));
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
        `/health?session_ids=${encodeURIComponent("conv_a,conv_b")}`,
        `/health?session_ids=${encodeURIComponent("conv_a,conv_b")}`,
      ]);
      expect(result.current.get("conv_b")?.runner_online).toBe(
        outcome === "success" ? false : undefined,
      );
    },
  );

  it("polls at the given interval and at once when the refresh key changes", async () => {
    vi.useFakeTimers();
    fetchMock.mockResolvedValue(mockHealth({ conv_a: { runner_online: true } }));
    const sessions = [input("conv_a")];
    const { result, rerender } = renderHook(
      ({ refreshKey }) => useRunnerHealth(sessions, 60_000, refreshKey),
      { initialProps: { refreshKey: "conv_a:true" } },
    );
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(result.current.get("conv_a")?.runner_online).toBe(true);

    await act(() => vi.advanceTimersByTimeAsync(59_000));
    expect(fetchMock).toHaveBeenCalledOnce();
    await act(() => vi.advanceTimersByTimeAsync(1_000));
    expect(fetchMock).toHaveBeenCalledTimes(2);

    fetchMock.mockResolvedValue(mockHealth({ conv_a: { runner_online: false } }));
    rerender({ refreshKey: "conv_a:false" });
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(result.current.get("conv_a")?.runner_online).toBe(false);
  });

  it("retries a failed refresh on the fast backoff, not the slow interval", async () => {
    vi.useFakeTimers();
    fetchMock.mockResolvedValue(mockHealth({ conv_a: { runner_online: false } }));
    const sessions = [input("conv_a")];
    const { result, rerender } = renderHook(
      ({ refreshKey }) => useRunnerHealth(sessions, 60_000, refreshKey),
      { initialProps: { refreshKey: "conv_a:false" } },
    );
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(fetchMock).toHaveBeenCalledOnce();

    fetchMock.mockRejectedValueOnce(new Error("offline"));
    fetchMock.mockResolvedValue(mockHealth({ conv_a: { runner_online: true } }));
    rerender({ refreshKey: "conv_a:true" });
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(result.current.get("conv_a")?.runner_online).toBe(false);

    await act(() => vi.advanceTimersByTimeAsync(20_000));
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(result.current.get("conv_a")?.runner_online).toBe(true);
  });

  it("retains an in-flight poll until the session IDs actually change", async () => {
    let finishHealth!: (response: Response) => void;
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        finishHealth = resolve;
      }),
    );
    const { result, rerender } = renderHook(({ sessions }) => useRunnerHealth(sessions), {
      initialProps: { sessions: [input("conv_a")] },
    });
    rerender({ sessions: [input("conv_a", "runner_new")] });
    expect(fetchMock).toHaveBeenCalledOnce();
    await act(async () => {
      finishHealth(mockHealth({ conv_a: { runner_online: true } }));
    });
    expect(result.current.get("conv_a")?.runner_online).toBe(true);

    fetchMock.mockResolvedValueOnce(mockHealth({ conv_b: { runner_online: false } }));
    rerender({ sessions: [input("conv_b")] });
    await waitFor(() => expect(result.current.has("conv_b")).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(result.current.has("conv_a")).toBe(false);

    rerender({ sessions: [] });
    expect(result.current.size).toBe(0);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("polls the given sessions and reflects host-aware server liveness", async () => {
    // runner_id null no longer means offline: a session is sent to /health,
    // and a host-bound session whose runner was reaped reads
    // runner_online=false / host_online=true because the host relaunches one
    // on the next message.
    fetchMock.mockResolvedValueOnce(
      mockHealth({
        conv_a: { runner_online: true, host_online: true, host_version: "1.2.3" },
        conv_b: { runner_online: false, host_online: true },
      }),
    );
    const { result } = renderHook(() => useRunnerHealth([input("conv_a"), input("conv_b")]));

    await waitFor(() => expect(result.current.size).toBe(2));
    // Assert all fields, not just structure: this proves the host-aware
    // server payload — including the bound host's version — made it through
    // the poll into the exposed map. conv_b omits host_version, which the
    // poll normalizes to null (same as host_online).
    expect(result.current.get("conv_a")).toEqual({
      runner_online: true,
      host_online: true,
      host_version: "1.2.3",
    });
    expect(result.current.get("conv_b")).toEqual({
      runner_online: false,
      host_online: true,
      host_version: null,
    });
    const [url] = fetchMock.mock.calls[0];
    expect(url).toBe(`/health?session_ids=${encodeURIComponent("conv_a,conv_b")}`);
  });

  it("reports a bound + online session as runner_online true", async () => {
    fetchMock.mockResolvedValueOnce(
      mockHealth({ conv_a: { runner_online: true, host_online: true } }),
    );
    const { result } = renderHook(() => useRunnerHealth([input("conv_a", "runner_x")]));

    await waitFor(() => expect(result.current.get("conv_a")?.runner_online).toBe(true));
  });

  it("reports a dead-runner-on-live-host as runner_online false, host_online true", async () => {
    // The server's runner_online is strict now: a reaped runner reads false
    // even though the host that would relaunch it is still up.
    fetchMock.mockResolvedValueOnce(
      mockHealth({ conv_a: { runner_online: false, host_online: true } }),
    );
    const { result } = renderHook(() => useRunnerHealth([input("conv_a", "runner_x")]));

    await waitFor(() => expect(result.current.has("conv_a")).toBe(true));
    expect(result.current.get("conv_a")).toEqual({
      runner_online: false,
      host_online: true,
      host_version: null,
    });
  });

  it("defaults host_online to null when the server omits it (not host-bound)", async () => {
    // A non-host-bound session has no host to be online; the server reports
    // host_online null (or omits it), and the poll normalizes to null.
    fetchMock.mockResolvedValueOnce(mockHealth({ conv_a: { runner_online: true } }));
    const { result } = renderHook(() => useRunnerHealth([input("conv_a")]));

    await waitFor(() => expect(result.current.has("conv_a")).toBe(true));
    expect(result.current.get("conv_a")).toEqual({
      runner_online: true,
      host_online: null,
      host_version: null,
    });
  });

  it.each([
    {
      trigger: "a desktop status change",
      listen: () => {
        let notify!: () => void;
        const unsubscribe = vi.fn();
        vi.spyOn(nativeBridge, "onHostStatusChanged").mockImplementation((callback) => {
          notify = callback;
          return unsubscribe;
        });
        return {
          fire: () => notify(),
          expectStopped: () => expect(unsubscribe).toHaveBeenCalledOnce(),
        };
      },
    },
    {
      trigger: "an app refresh request",
      listen: () => ({
        fire: refreshRunnerHealth,
        expectStopped: async () => {
          refreshRunnerHealth();
          await act(async () => {});
          expect(fetchMock).toHaveBeenCalledTimes(2);
        },
      }),
    },
  ])(
    "re-polls host liveness immediately on $trigger, and stops after unmount",
    async ({ listen }) => {
      const { fire, expectStopped } = listen();
      fetchMock.mockResolvedValueOnce(
        mockHealth({ conv_a: { runner_online: false, host_online: false } }),
      );
      const sessions = [input("conv_a")];
      const { result, unmount } = renderHook(() => useRunnerHealth(sessions));
      await waitFor(() => expect(result.current.get("conv_a")?.host_online).toBe(false));

      let finishHealth!: (response: Response) => void;
      fetchMock.mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          finishHealth = resolve;
        }),
      );
      act(() => fire());
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(result.current.get("conv_a")?.host_online).toBe(false);
      await act(async () => {
        finishHealth(mockHealth({ conv_a: { runner_online: false, host_online: true } }));
      });
      expect(result.current.get("conv_a")?.host_online).toBe(true);
      unmount();
      await expectStopped();
    },
  );

  it("reports each successful poll to its listeners until they unsubscribe", async () => {
    const heard = vi.fn();
    const unsubscribe = listenToPolls(heard);
    fetchMock.mockResolvedValueOnce({ ok: false, status: 503 } as Response);
    const sessions = [input("conv_a")];
    const { result } = renderHook(() => useRunnerHealth(sessions));
    await act(async () => {});
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(heard).not.toHaveBeenCalled();

    fetchMock.mockResolvedValueOnce(
      mockHealth({ conv_a: { runner_online: false, host_online: false } }),
    );
    act(() => refreshRunnerHealth());
    await waitFor(() => expect(heard).toHaveBeenCalledOnce());
    expect(heard.mock.calls[0][0].get("conv_a")).toEqual({
      runner_online: false,
      host_online: false,
      host_version: null,
    });

    unsubscribe();
    fetchMock.mockResolvedValueOnce(
      mockHealth({ conv_a: { runner_online: false, host_online: true } }),
    );
    act(() => refreshRunnerHealth());
    await waitFor(() => expect(result.current.get("conv_a")?.host_online).toBe(true));
    expect(heard).toHaveBeenCalledOnce();
  });

  it("tells listeners which polls the poll interval ran", async () => {
    vi.useFakeTimers();
    try {
      const heard = vi.fn();
      listenToPolls(heard);
      fetchMock.mockResolvedValue(
        mockHealth({ conv_a: { runner_online: false, host_online: false } }),
      );
      const sessions = [input("conv_a")];
      renderHook(() => useRunnerHealth(sessions));
      const scheduledFlags = () => heard.mock.calls.map(([, scheduled]) => scheduled);
      await act(() => vi.advanceTimersByTimeAsync(0));
      act(() => refreshRunnerHealth());
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(scheduledFlags()).toEqual([false, false]);

      await act(() => vi.advanceTimersByTimeAsync(10_000));
      expect(scheduledFlags()).toEqual([false, false, true]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("still reports a poll to later listeners when an earlier one throws", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const failure = new Error("listener broke");
    listenToPolls(() => {
      throw failure;
    });
    const heard = vi.fn();
    listenToPolls(heard);
    fetchMock.mockResolvedValue(
      mockHealth({ conv_a: { runner_online: false, host_online: false } }),
    );
    const sessions = [input("conv_a")];
    renderHook(() => useRunnerHealth(sessions));
    await waitFor(() => expect(heard).toHaveBeenCalledOnce());
    expect(warn).toHaveBeenCalledWith("[runner-health] poll listener failed", failure);

    act(() => refreshRunnerHealth());
    await waitFor(() => expect(heard).toHaveBeenCalledTimes(2));
  });

  it("ignores a stale poll that finishes after a desktop-triggered refresh", async () => {
    let notify!: () => void;
    vi.spyOn(nativeBridge, "onHostStatusChanged").mockImplementation((callback) => {
      notify = callback;
      return () => {};
    });
    let finishOldPoll!: (response: Response) => void;
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        finishOldPoll = resolve;
      }),
    );
    const heard = vi.fn();
    listenToPolls(heard);
    const sessions = [input("conv_a")];
    const { result } = renderHook(() => useRunnerHealth(sessions));
    fetchMock.mockResolvedValueOnce(
      mockHealth({ conv_a: { runner_online: false, host_online: true } }),
    );
    act(() => notify());
    await waitFor(() => expect(result.current.get("conv_a")?.host_online).toBe(true));
    await act(async () => {
      finishOldPoll(mockHealth({ conv_a: { runner_online: false, host_online: false } }));
    });
    expect(result.current.get("conv_a")?.host_online).toBe(true);
    expect(heard).toHaveBeenCalledOnce();
    expect(heard.mock.calls[0][0].get("conv_a")?.host_online).toBe(true);
  });

  it("polls nothing and stays empty when the session set is empty", async () => {
    const { result } = renderHook(() => useRunnerHealth([]));
    // Empty fallback set (nothing open) → no /health request, empty map.
    expect(fetchMock).not.toHaveBeenCalled();
    expect(result.current.size).toBe(0);
  });
});
