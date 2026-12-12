import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { createWithRateLimitRetries, rateLimitedCreateMessage } from "./rateLimitedCreate";

function answer(status: number, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify({ error_code: "REQUEST_LIMIT_EXCEEDED" }), {
    status,
    headers,
  });
}

describe("createWithRateLimitRetries", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    // Midpoint jitter: each wait is exactly its backoff base (1, 2, 4, 8, 16 s) or the hint.
    vi.spyOn(Math, "random").mockReturnValue(0.5);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("sends a refused create again on its own and returns the answer that got through", async () => {
    const send = vi
      .fn()
      .mockResolvedValueOnce(answer(429, { "Retry-After": "1" }))
      .mockResolvedValueOnce(answer(429, { "Retry-After": "1" }))
      .mockResolvedValueOnce(answer(201));
    const dismissed = vi.spyOn(toast, "dismiss");

    const created = createWithRateLimitRetries(send, "create-1");
    await vi.advanceTimersByTimeAsync(0);
    expect(send).toHaveBeenCalledTimes(1);
    // Waits the longer of Retry-After and the growing backoff: 1.125 s, then 2 s.
    await vi.advanceTimersByTimeAsync(1_124);
    expect(send).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);
    expect(send).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(2_000);

    expect((await created).status).toBe(201);
    expect(send).toHaveBeenCalledTimes(3);
    // The countdown toast is cleared once the create gets through.
    expect(dismissed).toHaveBeenCalledWith("create-1");
  });

  it("gives up with the last 429 once the shared retry budget runs out", async () => {
    const send = vi.fn().mockImplementation(async () => answer(429));

    const created = createWithRateLimitRetries(send, "create-2");
    await vi.advanceTimersByTimeAsync(60_000);

    expect((await created).status).toBe(429);
    // The first try, five retries at 1, 3, 7, 15 and 31 s, then the last try at 59 s,
    // the budget's edge: the next wait (30 s) would have ended past it.
    expect(send).toHaveBeenCalledTimes(7);
  });

  it("doesn't send once the budget has passed, even if its timer fires late", async () => {
    const send = vi
      .fn()
      .mockResolvedValueOnce(answer(429, { "Retry-After": "1" }))
      .mockResolvedValue(answer(201));

    const created = createWithRateLimitRetries(send, "create-5");
    await vi.advanceTimersByTimeAsync(0);
    // A hidden tab or a sleeping laptop: the clock runs on, the scheduled retry hasn't fired.
    vi.setSystemTime(Date.now() + 61_000);
    await vi.advanceTimersByTimeAsync(1_125);

    expect((await created).status).toBe(429);
    expect(send).toHaveBeenCalledOnce();
  });

  it.each([403, 500, 504])("doesn't retry a %i", async (status) => {
    const send = vi.fn().mockImplementation(async () => answer(status));

    const created = createWithRateLimitRetries(send, "create-3");
    await vi.advanceTimersByTimeAsync(60_000);

    expect((await created).status).toBe(status);
    expect(send).toHaveBeenCalledOnce();
  });

  it("doesn't retry a network failure", async () => {
    const send = vi.fn().mockRejectedValue(new TypeError("Failed to fetch"));

    await expect(createWithRateLimitRetries(send, "create-4")).rejects.toThrow("Failed to fetch");
    expect(send).toHaveBeenCalledOnce();
  });
});

describe("rateLimitedCreateMessage", () => {
  it("says the session wasn't created and names the wait", () => {
    expect(rateLimitedCreateMessage(10_000)).toBe(
      "Rate limited: session not created. Try again in 10s.",
    );
  });

  it("promises no wait when the limiter named none", () => {
    expect(rateLimitedCreateMessage(null)).toBe(
      "Rate limited: session not created. Try again shortly.",
    );
  });
});
