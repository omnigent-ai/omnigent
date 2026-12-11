// When a 429'd action retries: the longer of backoff and Retry-After, within its retry and time budget.
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  RATE_LIMITED_RETRIES_MAX,
  RATE_LIMITED_WAIT_MAX_MS,
  rateLimitedRetryAt,
} from "./rateLimitedRetry";
import { ApiError } from "./sessionsApi";

describe("rateLimitedRetryAt", () => {
  const now = 1_000_000;
  const throttled = (retryAfterMs: number | null) =>
    new ApiError("Too many requests", 429, "rate_limited", retryAfterMs);

  afterEach(() => vi.restoreAllMocks());

  it.each([
    // [retries so far, Retry-After, wait at the jitter's floor]
    [0, 10_000, 10_000], // the hint outlasts the backoff
    [0, 1_000, 1_000],
    [2, 1_000, 2_000], // a short hint doesn't hold the wait down as the backoff grows
    [3, null, 4_000],
  ])(
    "waits the longer of the backoff and the hint (retries %i, Retry-After %s)",
    (resends, hint, wait) => {
      vi.spyOn(Math, "random").mockReturnValue(0);
      expect(rateLimitedRetryAt(throttled(hint), { retries: resends, since: now }, now)).toEqual({
        at: now + wait,
        retries: resends + 1,
        since: now,
      });
    },
  );

  it("starts the budget at the first refusal", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    expect(rateLimitedRetryAt(throttled(1_000), undefined, now)).toEqual({
      at: now + 1_000,
      retries: 1,
      since: now,
    });
  });

  it("gives up after the most retries", () => {
    expect(
      rateLimitedRetryAt(throttled(1_000), { retries: RATE_LIMITED_RETRIES_MAX, since: now }, now),
    ).toBeNull();
  });

  it("gives up when the next wait would pass the time budget", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    const since = now - (RATE_LIMITED_WAIT_MAX_MS - 5_000);
    expect(rateLimitedRetryAt(throttled(10_000), { retries: 1, since }, now)).toBeNull();
    expect(rateLimitedRetryAt(throttled(1_000), { retries: 1, since }, now)).not.toBeNull();
  });
});
