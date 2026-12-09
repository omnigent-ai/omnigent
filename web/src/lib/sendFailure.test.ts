import { afterEach, describe, expect, it, vi } from "vitest";
import {
  describeSendFailure,
  RATE_LIMITED_RESENDS_MAX,
  RATE_LIMITED_WAIT_MAX_MS,
  rateLimitedResendAt,
} from "./sendFailure";
import { ApiError } from "./sessionsApi";

describe("describeSendFailure", () => {
  it.each([
    [10_000, "Try again in 10s."],
    [1_500, "Try again in 2s."],
    [60_000, "Try again in 1m."],
    [125_000, "Try again in 2m 5s."],
  ])("names a %i ms Retry-After wait on a throttled send", (retryAfterMs, next) => {
    const error = new ApiError("Too many requests", 429, "rate_limited", retryAfterMs);
    expect(describeSendFailure(error)).toEqual({
      message: `Rate limited: not sent. ${next}`,
      code: "rate_limited",
      throttled: true,
    });
  });

  it.each([null, 0])("promises no wait when a 429's Retry-After is %s", (retryAfterMs) => {
    const error = new ApiError(
      "Too many requests. Please wait a moment and try again.",
      429,
      null,
      retryAfterMs,
    );
    expect(describeSendFailure(error)).toEqual({
      message: "Rate limited: not sent. Try again shortly.",
      code: "",
      throttled: true,
    });
  });

  it("leaves other failures unthrottled", () => {
    const error = new ApiError("Session not found", 404, "not_found");
    expect(describeSendFailure(error)).toEqual({ message: "Session not found", code: "not_found" });
  });
});

describe("rateLimitedResendAt", () => {
  const now = 1_000_000;
  const throttled = (retryAfterMs: number | null) =>
    new ApiError("Too many requests", 429, "rate_limited", retryAfterMs);

  afterEach(() => vi.restoreAllMocks());

  it.each([
    // [resends so far, Retry-After, wait at the jitter's floor]
    [0, 10_000, 10_000], // the hint outlasts the backoff
    [0, 1_000, 1_000],
    [2, 1_000, 2_000], // a short hint doesn't hold the wait down as the backoff grows
    [3, null, 4_000],
  ])(
    "waits the longer of the backoff and the hint (resends %i, Retry-After %s)",
    (resends, hint, wait) => {
      vi.spyOn(Math, "random").mockReturnValue(0);
      expect(rateLimitedResendAt(throttled(hint), { resends, since: now }, now)).toEqual({
        resendAt: now + wait,
        resends: resends + 1,
        since: now,
      });
    },
  );

  it("starts the budget at the first refusal", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    expect(rateLimitedResendAt(throttled(1_000), undefined, now)).toEqual({
      resendAt: now + 1_000,
      resends: 1,
      since: now,
    });
  });

  it("gives up after the most resends", () => {
    expect(
      rateLimitedResendAt(throttled(1_000), { resends: RATE_LIMITED_RESENDS_MAX, since: now }, now),
    ).toBeNull();
  });

  it("gives up when the next wait would pass the time budget", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    const since = now - (RATE_LIMITED_WAIT_MAX_MS - 5_000);
    expect(rateLimitedResendAt(throttled(10_000), { resends: 1, since }, now)).toBeNull();
    expect(rateLimitedResendAt(throttled(1_000), { resends: 1, since }, now)).not.toBeNull();
  });
});
