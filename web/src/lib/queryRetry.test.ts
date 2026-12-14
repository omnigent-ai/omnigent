import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "./apiError";
import {
  APP_QUERY_DEFAULTS,
  isLastingRefusal,
  isRetryableRequestError,
  isTransientRequestError,
  queryRetryDelay,
  readTransientReadRetriesFrom,
  shouldRetryQuery,
} from "./queryRetry";
import { noteRateLimited, resetRateLimitWindowForTests } from "./throttleWindow";

const flag = { on: false };
readTransientReadRetriesFrom(() => flag.on);

/** How many times a query retries *error* before giving up. */
function retries(error: unknown): number {
  let count = 0;
  while (count < 100 && shouldRetryQuery(count, error)) count += 1;
  return count;
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("isRetryableRequestError", () => {
  it("retries server errors and throttling, not client errors the same request repeats", () => {
    for (const status of [500, 502, 503, 504, 408, 425, 429]) {
      expect(isRetryableRequestError(new ApiError("x", status, null))).toBe(true);
    }
    for (const status of [400, 401, 403, 404, 409, 422]) {
      expect(isRetryableRequestError(new ApiError("x", status, null))).toBe(false);
    }
  });

  it("retries wrong_replica, which clears once routing settles", () => {
    expect(isRetryableRequestError(new ApiError("moved", 400, "wrong_replica"))).toBe(true);
    expect(isRetryableRequestError(new ApiError("bad", 400, "invalid_input"))).toBe(false);
  });

  it("keeps retrying network failures and errors without a status", () => {
    expect(isRetryableRequestError(new TypeError("Failed to fetch"))).toBe(true);
    expect(isRetryableRequestError(new Error("500 Internal Server Error"))).toBe(true);
    expect(isRetryableRequestError(new Error("Unexpected token < in JSON"))).toBe(true);
  });

  it("reads the status from a bare status line", () => {
    expect(isRetryableRequestError(new Error("404 Not Found"))).toBe(false);
    expect(isRetryableRequestError(new Error("403 "))).toBe(false);
    expect(isRetryableRequestError(new Error("502 Bad Gateway"))).toBe(true);
    // Only a 4xx or 5xx reads as a status line.
    expect(isRetryableRequestError(new Error("200 items failed to load"))).toBe(true);
  });
});

describe("isTransientRequestError", () => {
  it("counts gateway errors, throttling, timeouts, wrong_replica and dropped connections", () => {
    for (const status of [502, 503, 504, 408, 425, 429]) {
      expect(isTransientRequestError(new ApiError("x", status, null))).toBe(true);
      expect(isTransientRequestError(new Error(`${status} Something`))).toBe(true);
    }
    expect(isTransientRequestError(new ApiError("moved", 400, "wrong_replica"))).toBe(true);
    expect(isTransientRequestError(new TypeError("Failed to fetch"))).toBe(true);
  });

  it("doesn't count server bugs, client errors or unknown failures", () => {
    for (const status of [500, 501, 400, 403, 404]) {
      expect(isTransientRequestError(new ApiError("x", status, null))).toBe(false);
    }
    expect(isTransientRequestError(new Error("Unexpected token < in JSON"))).toBe(false);
  });
});

describe("shouldRetryQuery", () => {
  afterEach(() => {
    flag.on = false;
  });

  it("never retries a client error or a ban", () => {
    expect(retries(new ApiError("missing", 404, null))).toBe(0);
    expect(retries(new Error("404 Not Found"))).toBe(0);
    expect(retries(new ApiError("Your access has been blocked.", 403, "user_blocked"))).toBe(0);
  });

  it("retries a 500 at most twice, flag or not", () => {
    expect(retries(new ApiError("boom", 500, null))).toBe(2);
    expect(retries(new Error("500 Internal Server Error"))).toBe(2);
    flag.on = true;
    expect(retries(new ApiError("boom", 500, null))).toBe(2);
  });

  it("retries a transient failure 3 times, or through the read budget with the flag on", () => {
    const transient = [
      new ApiError("x", 502, null),
      new Error("503 "),
      new TypeError("Failed to fetch"),
    ];
    for (const error of transient) expect(retries(error)).toBe(3);
    flag.on = true;
    for (const error of transient) expect(retries(error)).toBe(5);
  });

  it("keeps 3 retries for an error without a status", () => {
    expect(retries(new Error("Unexpected token < in JSON"))).toBe(3);
    flag.on = true;
    expect(retries(new Error("Unexpected token < in JSON"))).toBe(3);
  });

  it("fits the budget retries' nominal waits in the 60 s read budget", () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    flag.on = true;
    const waits = Array.from({ length: retries(new Error("502 ")) }, (_, n) =>
      queryRetryDelay(n, new Error("502 ")),
    );
    expect(waits.reduce((a, b) => a + b, 0)).toBeLessThanOrEqual(60_000);
    expect(waits.reduce((a, b) => a + b, 0) + queryRetryDelay(waits.length, null)).toBeGreaterThan(
      60_000,
    );
  });
});

describe("isLastingRefusal", () => {
  it.each([401, 403, 404])("treats a %i as refused for good", (status) => {
    expect(isLastingRefusal(new ApiError("x", status, null))).toBe(true);
  });

  it.each([500, 503, 429, 408, 400, 409])("doesn't treat a %i as refused for good", (status) => {
    expect(isLastingRefusal(new ApiError("x", status, null))).toBe(false);
  });

  it("doesn't treat a network failure or an error without a status as refused", () => {
    expect(isLastingRefusal(new TypeError("Failed to fetch"))).toBe(false);
    expect(isLastingRefusal(new Error("404"))).toBe(false);
    expect(isLastingRefusal(null)).toBe(false);
  });
});

describe("queryRetryDelay", () => {
  it("doubles from 1 s and jitters to 50–150% of it", () => {
    const random = vi.spyOn(Math, "random").mockReturnValue(0.5);
    expect([0, 1, 2].map((n) => queryRetryDelay(n, new Error("x")))).toEqual([1_000, 2_000, 4_000]);
    random.mockReturnValue(0);
    expect(queryRetryDelay(0, new Error("x"))).toBe(500);
    random.mockReturnValue(1);
    expect(queryRetryDelay(0, new Error("x"))).toBe(1_500);
  });

  it("caps the base at 30 s before jittering it", () => {
    const random = vi.spyOn(Math, "random").mockReturnValue(0.5);
    expect(queryRetryDelay(20, new Error("x"))).toBe(30_000);
    random.mockReturnValue(0);
    expect(queryRetryDelay(20, new Error("x"))).toBe(15_000);
    random.mockReturnValue(1);
    expect(queryRetryDelay(20, new Error("x"))).toBe(45_000);
  });

  it("waits the server's Retry-After, bounded, stretched by up to a quarter", () => {
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    expect(queryRetryDelay(0, new ApiError("slow down", 429, null, 12_000))).toBe(12_000);
    expect(queryRetryDelay(0, new ApiError("slow down", 429, null, 10 * 60_000))).toBe(60_000);
    random.mockReturnValue(1);
    expect(queryRetryDelay(0, new ApiError("slow down", 429, null, 12_000))).toBe(15_000);
    // An oversized hint is capped at 60 s, then stretched to at most 75 s.
    expect(queryRetryDelay(0, new ApiError("slow down", 429, null, 10 * 60_000))).toBe(75_000);
    // A zero hint means "now"; an absent one falls back to the jittered backoff.
    expect(queryRetryDelay(0, new ApiError("now", 503, null, 0))).toBe(0);
    random.mockReturnValue(0);
    expect(queryRetryDelay(0, new ApiError("plain", 503, null))).toBe(500);
  });
});

describe("queryRetryDelay under a rate limit", () => {
  afterEach(() => {
    resetRateLimitWindowForTests();
    vi.useRealTimers();
  });

  it("never retries before the page's rate-limit window passes, whatever the error", () => {
    vi.useFakeTimers();
    vi.spyOn(Math, "random").mockReturnValue(0);
    noteRateLimited(20_000);
    // A fetcher that throws a plain Error loses the response's Retry-After.
    expect(queryRetryDelay(0, new Error("429 Too Many Requests"))).toBe(20_000);
    expect(queryRetryDelay(0, new ApiError("slow down", 429, null, 12_000))).toBe(20_000);
    vi.advanceTimersByTime(20_000);
    expect(queryRetryDelay(0, new Error("429 Too Many Requests"))).toBe(500);
  });
});

describe("APP_QUERY_DEFAULTS", () => {
  it("paces and bounds retries for every query in both app roots", () => {
    expect(APP_QUERY_DEFAULTS.retryDelay).toBe(queryRetryDelay);
    expect(APP_QUERY_DEFAULTS.retry).toBe(shouldRetryQuery);
  });
});
