import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useBranchPullRequest } from "./useBranchPullRequest";
import { githubPollFocus } from "@/lib/githubPollFocus";
import { githubPollIdle } from "@/lib/githubPollIdle";
import { readPullRequestRpc } from "@/lib/pullRequestRpc";

vi.mock("@/pullRequestPage/pullRequestPageRoute", () => ({
  usePullRequestMethodServed: () => true,
}));
vi.mock("./sessionFreePullRequestScope", () => ({
  useIsSessionFreePullRequestScope: () => false,
}));
vi.mock("@/lib/pullRequestRpc", () => ({
  readPullRequestRpc: vi.fn(),
}));

let queryClient: QueryClient;
const emptyAnswer = { data: [], has_more: false };

function renderDiscovery(poll = true, enabled = true) {
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return renderHook(() => useBranchPullRequest("session-1", "feature", { enabled, poll }), {
    wrapper: Wrapper,
  });
}

async function advance(milliseconds: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(milliseconds);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(1_000_000);
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.mocked(readPullRequestRpc).mockReset().mockResolvedValue(emptyAnswer);
  vi.spyOn(githubPollFocus, "pollPaused").mockReturnValue(false);
  vi.spyOn(githubPollIdle, "pollFactor").mockReturnValue(1);
});

afterEach(() => {
  cleanup();
  queryClient.clear();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("branch pull request polling", () => {
  it("keeps the ten-second cadence while the window is active", async () => {
    renderDiscovery();
    await advance(0);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(1);
    await advance(9_999);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(2);
  });

  it("uses the existing idle pacer for background branch discovery", async () => {
    vi.mocked(githubPollIdle.pollFactor).mockReturnValue(4);
    renderDiscovery();
    await advance(0);
    await advance(39_999);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(2);
  });

  it("stops automatic lookups while the focus pacer holds them", async () => {
    vi.mocked(githubPollFocus.pollPaused).mockReturnValue(true);
    renderDiscovery();
    await advance(600_000);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(1);
  });

  it("backs off consecutive failures and restores the cadence after an answer", async () => {
    vi.mocked(readPullRequestRpc).mockRejectedValue(new Error("host unavailable"));
    renderDiscovery();
    await advance(0);
    await advance(59_999);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(2);
    await advance(119_999);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(2);
    vi.mocked(readPullRequestRpc).mockResolvedValue(emptyAnswer);
    await advance(1);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(3);
    await advance(10_000);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(4);
  });

  it("does not schedule recovery reads when polling was not requested", async () => {
    vi.mocked(readPullRequestRpc).mockRejectedValue(new Error("host unavailable"));
    renderDiscovery(false);
    await advance(180_000);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(1);
  });

  it("does not start the pacers or read when branch discovery is disabled", async () => {
    renderDiscovery(true, false);
    await advance(600_000);
    expect(readPullRequestRpc).not.toHaveBeenCalled();
    expect(githubPollFocus.pollPaused).not.toHaveBeenCalled();
    expect(githubPollIdle.pollFactor).not.toHaveBeenCalled();
  });

  it("cancels an abandoned lookup instead of leaving its request running", async () => {
    vi.mocked(readPullRequestRpc).mockImplementation(() => new Promise(() => {}));
    const view = renderDiscovery();
    await advance(120_000);
    expect(readPullRequestRpc).toHaveBeenCalledTimes(1);
    const signal = vi.mocked(readPullRequestRpc).mock.calls[0]![3];
    expect(signal).toBeInstanceOf(AbortSignal);
    expect(signal?.aborted).toBe(false);
    view.unmount();
    expect(signal?.aborted).toBe(true);
  });
});
