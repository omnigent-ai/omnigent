import { act, cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import {
  RATE_LIMITED_AFTER_REFUSALS,
  RATE_LIMIT_MAX_MS,
  noteAnswered,
  noteRateLimited,
  resetRateLimitWindowForTests,
} from "@/lib/throttleWindow";
import { retryRateLimitedConversationLoads } from "@/store/chatStore";
import { RateLimitBanner } from "./RateLimitBanner";

vi.mock("@/store/chatStore", () => ({ retryRateLimitedConversationLoads: vi.fn() }));

let reads = 0;
// While true, every read is refused, as by a server still enforcing its limit.
let serverRefuses = false;

function FailedRead({ name = "rate-limited-read" }: { name?: string }) {
  useQuery({
    queryKey: [name],
    queryFn: () => {
      reads += 1;
      return reads === 1 || serverRefuses
        ? Promise.reject(new Error("429 Too Many Requests"))
        : Promise.resolve(1);
    },
    retry: false,
  });
  return null;
}

beforeEach(() => {
  vi.useFakeTimers();
  resetRateLimitWindowForTests();
  reads = 0;
  serverRefuses = false;
});

afterEach(() => {
  cleanup();
  resetRateLimitWindowForTests();
  vi.useRealTimers();
  vi.clearAllMocks();
});

function refuse(times: number, retryAfterMs: number | null) {
  act(() => {
    for (let refusal = 0; refusal < times; refusal += 1) noteRateLimited(retryAfterMs);
  });
}

it("says nothing about a scattered 429, then counts down while 429s keep coming", () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RateLimitBanner />
    </QueryClientProvider>,
  );
  refuse(RATE_LIMITED_AFTER_REFUSALS - 1, 5_000);
  expect(screen.queryByRole("status")).toBeNull();

  refuse(1, 5_000);
  expect(screen.getByRole("status")).toHaveTextContent(
    "Too many requests right now. Retrying in 5 s.",
  );
  act(() => vi.advanceTimersByTime(2_000));
  expect(screen.getByRole("status")).toHaveTextContent("Retrying in 3 s.");
  act(() => vi.advanceTimersByTime(3_000));
  expect(screen.getByRole("status")).toHaveTextContent("Too many requests right now. Retrying…");
});

it("clears once a request gets through and refreshes only what failed", async () => {
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <FailedRead />
      <RateLimitBanner />
    </QueryClientProvider>,
  );
  await act(async () => {
    await vi.runOnlyPendingTimersAsync();
  });
  expect(client.getQueryState(["rate-limited-read"])?.status).toBe("error");
  refuse(RATE_LIMITED_AFTER_REFUSALS, null);
  expect(screen.getByRole("status")).toBeInTheDocument();

  await act(async () => {
    vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
    noteAnswered();
    await vi.runOnlyPendingTimersAsync();
  });
  expect(screen.queryByRole("status")).toBeNull();
  expect(reads).toBe(2);
  expect(client.getQueryState(["rate-limited-read"])?.status).toBe("success");
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);

  // A later success with no limit in between refreshes nothing more.
  await act(async () => {
    noteAnswered();
    await vi.runOnlyPendingTimersAsync();
  });
  expect(reads).toBe(2);
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);
});

it("reads again only one failed read when a stray success lands while the server still refuses", async () => {
  const client = new QueryClient();
  serverRefuses = true;
  render(
    <QueryClientProvider client={client}>
      <FailedRead name="first" />
      <FailedRead name="second" />
      <RateLimitBanner />
    </QueryClientProvider>,
  );
  await act(async () => {
    await vi.runOnlyPendingTimersAsync();
  });
  expect(reads).toBe(2);
  refuse(RATE_LIMITED_AFTER_REFUSALS, 5_000);

  // One request got through, but the server still refuses the rest.
  await act(async () => {
    noteAnswered();
    await vi.runOnlyPendingTimersAsync();
  });
  expect(screen.queryByRole("status")).toBeNull();
  expect(reads).toBe(3);
  expect(retryRateLimitedConversationLoads).not.toHaveBeenCalled();
});
