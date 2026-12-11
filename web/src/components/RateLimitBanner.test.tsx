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
import { ApiError } from "@/lib/sessionsApi";
import { retryRateLimitedConversationLoads } from "@/store/chatStore";
import { RateLimitBanner } from "./RateLimitBanner";

vi.mock("@/store/chatStore", () => ({ retryRateLimitedConversationLoads: vi.fn() }));

let reads = 0;
let otherReads = 0;
// While true, every read is refused, as by a server still enforcing its limit.
let serverRefuses = false;

function FailedRead({ name = "rate-limited-read" }: { name?: string }) {
  useQuery({
    queryKey: [name],
    queryFn: () => {
      reads += 1;
      // A refusal passes through the page's response observer before the read fails.
      if (serverRefuses) noteRateLimited(5_000);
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
  otherReads = 0;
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
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(client.getQueryState(["rate-limited-read"])?.status).toBe("error");
  refuse(RATE_LIMITED_AFTER_REFUSALS, null);
  expect(screen.getByRole("status")).toBeInTheDocument();

  await act(async () => {
    vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
    noteAnswered();
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(screen.queryByRole("status")).toBeNull();
  expect(reads).toBe(2);
  expect(client.getQueryState(["rate-limited-read"])?.status).toBe("success");
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);

  // A later success with no limit in between refreshes nothing more.
  await act(async () => {
    noteAnswered();
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(reads).toBe(2);
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);
});

it("re-reads one failed read per paced try while a stray success lands and the server still refuses", async () => {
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
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(reads).toBe(2);
  refuse(RATE_LIMITED_AFTER_REFUSALS, 5_000);

  // One request got through, but the server still refuses the rest.
  await act(async () => {
    noteAnswered();
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(screen.queryByRole("status")).toBeNull();
  expect(reads).toBe(3);
  expect(retryRateLimitedConversationLoads).not.toHaveBeenCalled();

  // While the server keeps refusing, it tries again after the page's wait...
  await act(async () => {
    await vi.advanceTimersByTimeAsync(7_000);
  });
  expect(reads).toBe(4);
  // ...and not sooner: each refusal holds the next try back at least its 5 s.
  serverRefuses = false;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2_500);
  });
  expect(reads).toBe(4);
  expect(retryRateLimitedConversationLoads).not.toHaveBeenCalled();

  // Once the server answers, the next try recovers both reads and the conversations.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(RATE_LIMIT_MAX_MS * 2);
  });
  expect(reads).toBe(6);
  expect(client.getQueryState(["first"])?.status).toBe("success");
  expect(client.getQueryState(["second"])?.status).toBe("success");
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);
});

it("recovers on the next try when the limit has lifted by then", async () => {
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
    await vi.advanceTimersByTimeAsync(50);
  });
  refuse(RATE_LIMITED_AFTER_REFUSALS, 5_000);
  await act(async () => {
    noteAnswered();
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(reads).toBe(3);

  serverRefuses = false;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(7_000);
  });
  expect(reads).toBe(5);
  expect(client.getQueryState(["first"])?.status).toBe("success");
  expect(client.getQueryState(["second"])?.status).toBe("success");
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);
});

it("skips a queued read that recovered while an earlier one was read again", async () => {
  const client = new QueryClient();
  let slowReads = 0;
  let releaseSlow: (() => void) | undefined;
  function SlowRead() {
    useQuery({
      queryKey: ["slow"],
      queryFn: () => {
        slowReads += 1;
        if (slowReads === 1) return Promise.reject(new Error("429 Too Many Requests"));
        return new Promise<number>((resolve) => {
          releaseSlow = () => resolve(1);
        });
      },
      retry: false,
    });
    return null;
  }
  render(
    <QueryClientProvider client={client}>
      <SlowRead />
      <FailedRead name="second" />
      <RateLimitBanner />
    </QueryClientProvider>,
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(reads).toBe(1);
  refuse(RATE_LIMITED_AFTER_REFUSALS, 5_000);

  await act(async () => {
    vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
    noteAnswered();
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(slowReads).toBe(2);
  // The second read recovers on its own while the first is still being read.
  act(() => client.setQueryData(["second"], 1));
  await act(async () => {
    releaseSlow?.();
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(reads).toBe(1);
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);
});

it("tries again at the page's wait when a conversation load is refused again", async () => {
  // A refused reload passes through the page's response observer, like any 429.
  vi.mocked(retryRateLimitedConversationLoads)
    .mockImplementationOnce(async () => {
      noteRateLimited(5_000);
      return true;
    })
    .mockResolvedValue(false);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RateLimitBanner />
    </QueryClientProvider>,
  );
  refuse(RATE_LIMITED_AFTER_REFUSALS, 5_000);
  await act(async () => {
    noteAnswered();
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);

  // Not before the page's wait is out.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(4_000);
  });
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(RATE_LIMIT_MAX_MS * 2);
  });
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(2);
  // That one got through, so nothing more.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(RATE_LIMIT_MAX_MS * 2);
  });
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(2);
});

it("re-reads what failed when the wait runs out with no other traffic, and clears the notice", async () => {
  const client = new QueryClient();
  serverRefuses = true;
  render(
    <QueryClientProvider client={client}>
      <FailedRead />
      <RateLimitBanner />
    </QueryClientProvider>,
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(50);
  });
  refuse(RATE_LIMITED_AFTER_REFUSALS, 5_000);
  expect(screen.getByRole("status")).toBeInTheDocument();

  // Still refused at the wait's end: the notice stays and waits again.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(6_000);
  });
  expect(reads).toBe(2);
  expect(screen.getByRole("status")).toBeInTheDocument();

  // The limit lifts, though nothing else on the page sends a request.
  serverRefuses = false;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(8_000);
  });
  expect(reads).toBe(3);
  expect(client.getQueryState(["rate-limited-read"])?.status).toBe("success");
  expect(screen.queryByRole("status")).toBeNull();
});

it("re-reads a read that gave up at the wait's end, though the page was never marked limited", async () => {
  const client = new QueryClient();
  serverRefuses = true;
  render(
    <QueryClientProvider client={client}>
      <RateLimitBanner />
      <FailedRead />
    </QueryClientProvider>,
  );
  // One refusal, then other requests get through: no notice, and no lift will come.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(reads).toBe(1);
  expect(screen.queryByRole("status")).toBeNull();

  serverRefuses = false;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(7_000);
  });
  expect(reads).toBe(2);
  expect(client.getQueryState(["rate-limited-read"])?.status).toBe("success");
  expect(screen.queryByRole("status")).toBeNull();
});

it("clears the notice at the wait's end when nothing failed is left to re-read", async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RateLimitBanner />
    </QueryClientProvider>,
  );
  refuse(RATE_LIMITED_AFTER_REFUSALS, 5_000);
  expect(screen.getByRole("status")).toBeInTheDocument();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(6_000);
  });
  expect(screen.queryByRole("status")).toBeNull();
});

it("looks again after a pass for a read that gave up while it ran", async () => {
  const client = new QueryClient();
  let slowReads = 0;
  let releaseSlow: (() => void) | undefined;
  function SlowRead() {
    useQuery({
      queryKey: ["slow"],
      queryFn: () => {
        slowReads += 1;
        if (slowReads === 1) {
          noteRateLimited(5_000);
          return Promise.reject(new Error("429 Too Many Requests"));
        }
        return new Promise<number>((resolve) => {
          releaseSlow = () => resolve(1);
        });
      },
      retry: false,
    });
    return null;
  }
  let lateReads = 0;
  let refuseLate: (() => void) | undefined;
  function LateRead() {
    useQuery({
      queryKey: ["late"],
      queryFn: () => {
        lateReads += 1;
        if (lateReads > 1) return Promise.resolve(2);
        return new Promise<number>((_resolve, reject) => {
          refuseLate = () => {
            noteRateLimited(5_000);
            reject(new Error("429 Too Many Requests"));
          };
        });
      },
      retry: false,
    });
    return null;
  }
  render(
    <QueryClientProvider client={client}>
      <RateLimitBanner />
      <SlowRead />
      <LateRead />
    </QueryClientProvider>,
  );
  // The first read failed; at the wait's end a pass re-reads it, and that read hangs.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(7_000);
  });
  expect(slowReads).toBe(2);
  // The other read gives up with a 429 during that pass, and its wait ends mid-pass.
  await act(async () => {
    refuseLate?.();
    await vi.advanceTimersByTimeAsync(7_000);
  });
  expect(lateReads).toBe(1);
  // Once the running pass settles, the next wait's end re-reads it, with no click.
  await act(async () => {
    releaseSlow?.();
    await vi.advanceTimersByTimeAsync(8_000);
  });
  expect(lateReads).toBe(2);
  expect(client.getQueryState(["late"])?.status).toBe("success");
});

function AlwaysFailingRead({ name, error }: { name: string; error: Error }) {
  useQuery({
    queryKey: [name],
    queryFn: () => {
      otherReads += 1;
      return Promise.reject(error);
    },
    retry: false,
  });
  return null;
}

it("doesn't let an unrelated failure hold back the rest of the recovery", async () => {
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      {/* A read that will never succeed and that a retry can't fix: not re-read. */}
      <AlwaysFailingRead name="gone" error={new ApiError("Not found", 404, null)} />
      {/* A read that fails again for its own reasons, not a 429: re-read, then passed over. */}
      <AlwaysFailingRead name="broken" error={new Error("socket hang up")} />
      <FailedRead />
      <RateLimitBanner />
    </QueryClientProvider>,
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(otherReads).toBe(2);
  refuse(RATE_LIMITED_AFTER_REFUSALS, 5_000);

  await act(async () => {
    vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
    noteAnswered();
    await vi.advanceTimersByTimeAsync(50);
  });
  expect(otherReads).toBe(3);
  expect(reads).toBe(2);
  expect(retryRateLimitedConversationLoads).toHaveBeenCalledTimes(1);
});
