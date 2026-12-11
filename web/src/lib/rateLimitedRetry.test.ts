// When a 429'd action retries: the longer of backoff and Retry-After, within its time budget.
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  RATE_LIMITED_FINAL_TRY_LEAD_MS,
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

  it("keeps retrying under a 1 s hint until the time budget, not after four tries", () => {
    // Mid jitter: the hint with its jitter (1.125 s) first, then the backoff itself:
    // 2, 4, 8 and 16 s.
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    const retriesAt: number[] = [];
    let prior: { retries: number; since: number } | undefined;
    let at = now;
    // Bounded, so a policy that never gives up fails here instead of hanging.
    for (let attempt = 0; attempt < 10; attempt += 1) {
      const next = rateLimitedRetryAt(throttled(1_000), prior, at);
      if (next === null) break;
      retriesAt.push(next.at - now);
      prior = next;
      at = next.at;
    }
    expect(rateLimitedRetryAt(throttled(1_000), prior, at)).toBeNull();
    // The next wait (30 s) would end past the 60 s budget, so the last try comes at its
    // edge instead; refused there, it gives up.
    const edge = RATE_LIMITED_WAIT_MAX_MS - RATE_LIMITED_FINAL_TRY_LEAD_MS;
    expect(retriesAt).toEqual([1_125, 3_125, 7_125, 15_125, 31_125, edge]);
    expect(Math.max(...retriesAt)).toBeLessThan(RATE_LIMITED_WAIT_MAX_MS);
  });

  it("makes the last try at the budget's edge when the next wait would end past it", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    const since = now - 50_000;
    // The backoff after five retries (at least 15 s) would end at 65 s.
    expect(rateLimitedRetryAt(throttled(1_000), { retries: 5, since }, now)).toEqual({
      at: since + RATE_LIMITED_WAIT_MAX_MS - RATE_LIMITED_FINAL_TRY_LEAD_MS,
      retries: 6,
      since,
    });
  });

  it.each([
    // [Retry-After, the latest refusal that still gets the last try, in ms since the first]
    [null, 58_000], // without a hint, a second before the edge
    [1_000, 58_000],
    [10_000, 49_000], // the hint fits exactly before the edge
  ])(
    "makes the last try only when the hint fits before the edge (Retry-After %s)",
    (hint, latestMs) => {
      vi.spyOn(Math, "random").mockReturnValue(0);
      const since = now - latestMs;
      const edge = since + RATE_LIMITED_WAIT_MAX_MS - RATE_LIMITED_FINAL_TRY_LEAD_MS;
      expect(rateLimitedRetryAt(throttled(hint), { retries: 5, since }, now)?.at).toBe(edge);
      // A millisecond later the hint reaches past the edge: it gives up instead.
      expect(rateLimitedRetryAt(throttled(hint), { retries: 5, since }, now + 1)).toBeNull();
    },
  );

  it("gives up once refused at the edge", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    const since = now - (RATE_LIMITED_WAIT_MAX_MS - RATE_LIMITED_FINAL_TRY_LEAD_MS);
    expect(rateLimitedRetryAt(throttled(1_000), { retries: 6, since }, now)).toBeNull();
    expect(rateLimitedRetryAt(throttled(null), { retries: 6, since }, now)).toBeNull();
  });

  it("gives up when the next wait would pass the time budget", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    const since = now - (RATE_LIMITED_WAIT_MAX_MS - 5_000);
    expect(rateLimitedRetryAt(throttled(10_000), { retries: 1, since }, now)).toBeNull();
    expect(rateLimitedRetryAt(throttled(1_000), { retries: 1, since }, now)).not.toBeNull();
  });
});
