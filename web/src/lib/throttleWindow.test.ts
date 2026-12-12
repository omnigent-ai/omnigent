import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { observeServerResponse } from "./serverRestart";
import {
  RATE_LIMITED_AFTER_REFUSALS,
  RATE_LIMIT_BASE_MS,
  RATE_LIMIT_MAX_MS,
  RATE_LIMIT_WAIT_JITTER,
  RETRY_AFTER_MAX_MS,
  closeReasonRetryAfterMs,
  isPageRateLimited,
  noteAnswered,
  noteRateLimited,
  rateLimitRemainingMs,
  rateLimitWaitMs,
  registerRateLimitRecovery,
  resetRateLimitWindowForTests,
  runRateLimitRecoveries,
  subscribePageRateLimit,
} from "./throttleWindow";

describe("the page's rate-limit window", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(1_000_000);
    // Midpoint jitter: a no-Retry-After window is exactly its base, and a wait
    // is the remaining window stretched by half of the maximum stretch.
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    resetRateLimitWindowForTests();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  const stretched = (remainingMs: number) => remainingMs * (1 + 0.5 * RATE_LIMIT_WAIT_JITTER);

  it("holds nothing back until a request is rate limited", () => {
    expect(rateLimitWaitMs()).toBe(0);
  });

  it("draws the first backoff from half to one and a half times its base", () => {
    const random = vi.mocked(Math.random);
    random.mockReturnValue(0);
    noteRateLimited(null);
    expect(rateLimitRemainingMs()).toBe(RATE_LIMIT_BASE_MS / 2);

    resetRateLimitWindowForTests();
    random.mockReturnValue(0.999);
    noteRateLimited(null);
    expect(rateLimitRemainingMs()).toBeCloseTo(1.5 * RATE_LIMIT_BASE_MS, -1);
  });

  it("waits out a Retry-After, capped, and then opens", () => {
    noteRateLimited(10_000);
    expect(rateLimitWaitMs()).toBe(stretched(10_000));
    vi.advanceTimersByTime(4_000);
    expect(rateLimitWaitMs()).toBe(stretched(6_000));
    vi.advanceTimersByTime(6_000);
    expect(rateLimitWaitMs()).toBe(0);

    noteRateLimited(10 * RETRY_AFTER_MAX_MS);
    expect(rateLimitWaitMs()).toBe(stretched(RETRY_AFTER_MAX_MS));
  });

  it("doubles the wait only for retries refused again, up to the cap", () => {
    noteRateLimited(null);
    expect(rateLimitWaitMs()).toBe(stretched(RATE_LIMIT_BASE_MS));
    // More 429s from the same burst don't lengthen it.
    noteRateLimited(null);
    noteRateLimited(null);
    expect(rateLimitWaitMs()).toBe(stretched(RATE_LIMIT_BASE_MS));

    const waits: number[] = [];
    for (let refusal = 0; refusal < 8; refusal += 1) {
      vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
      noteRateLimited(null);
      waits.push(rateLimitWaitMs());
    }
    expect(waits).toEqual(
      [2_000, 4_000, 8_000, 16_000, 30_000, 30_000, 30_000, 30_000].map(stretched),
    );
  });

  it("keeps escalating through a success that arrives while the window is open", () => {
    noteRateLimited(null);
    // A request sent before the limit hit can still succeed inside the window.
    noteAnswered();
    vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
    noteRateLimited(null);
    expect(rateLimitWaitMs()).toBe(stretched(2 * RATE_LIMIT_BASE_MS));
  });

  it("keeps growing the wait when every 429 asks for only a second", () => {
    // The platform proxy's 429 says `Retry-After: 1` however long its limit lasts.
    const waits: number[] = [];
    for (let refusal = 0; refusal < 6; refusal += 1) {
      vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
      noteRateLimited(1_000);
      waits.push(rateLimitWaitMs());
    }
    expect(waits).toEqual([1_000, 2_000, 4_000, 8_000, 16_000, 30_000].map(stretched));
  });

  it("starts the backoff over after a success", () => {
    noteRateLimited(null);
    vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
    noteRateLimited(null);
    expect(rateLimitWaitMs()).toBe(stretched(2 * RATE_LIMIT_BASE_MS));

    vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
    noteAnswered();
    noteRateLimited(null);
    expect(rateLimitWaitMs()).toBe(stretched(RATE_LIMIT_BASE_MS));
  });

  it("is opened by any 429 the page's requests get, and its backoff reset by a success", async () => {
    await observeServerResponse(async () =>
      Promise.resolve(new Response("{}", { status: 429, headers: { "Retry-After": "7" } })),
    );
    expect(rateLimitWaitMs()).toBe(stretched(7_000));

    // A platform 429 carries no Retry-After and no Omnigent error body.
    vi.advanceTimersByTime(7_000);
    const platform429 = () =>
      observeServerResponse(async () =>
        Promise.resolve(new Response('{"error_code":"REQUEST_LIMIT_EXCEEDED"}', { status: 429 })),
      );
    // Refused again after the first window passed: the backoff has doubled.
    await platform429();
    expect(rateLimitWaitMs()).toBe(stretched(2 * RATE_LIMIT_BASE_MS));

    vi.advanceTimersByTime(RATE_LIMIT_MAX_MS);
    await observeServerResponse(async () => Promise.resolve(new Response("{}", { status: 200 })));
    await platform429();
    expect(rateLimitWaitMs()).toBe(stretched(RATE_LIMIT_BASE_MS));
  });

  it("ignores a 429 the caller aborted before it arrived", async () => {
    const controller = new AbortController();
    controller.abort();
    await observeServerResponse(
      async () => Promise.resolve(new Response("{}", { status: 429 })),
      controller.signal,
    );
    expect(rateLimitWaitMs()).toBe(0);
  });
});

describe("whether the page is rate limited", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetRateLimitWindowForTests();
  });

  afterEach(() => {
    resetRateLimitWindowForTests();
    vi.useRealTimers();
  });

  it("turns on after 429s in a row and off at the next success, telling listeners once each", () => {
    const heard: boolean[] = [];
    subscribePageRateLimit((limited) => heard.push(limited));
    for (let refusal = 1; refusal < RATE_LIMITED_AFTER_REFUSALS; refusal += 1)
      noteRateLimited(null);
    expect(isPageRateLimited()).toBe(false);
    noteRateLimited(5_000);
    noteRateLimited(5_000);
    expect(isPageRateLimited()).toBe(true);
    expect(rateLimitRemainingMs()).toBe(5_000);

    vi.advanceTimersByTime(5_000);
    noteAnswered();
    noteAnswered();
    expect(isPageRateLimited()).toBe(false);
    expect(heard).toEqual([true, false]);
  });

  it("clears on any success but keeps the backoff until a quiet window has passed", () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    for (let refusal = 0; refusal < RATE_LIMITED_AFTER_REFUSALS; refusal += 1)
      noteRateLimited(null);
    // A request sent before the limit hit, or to a route that isn't limited.
    noteAnswered();
    expect(isPageRateLimited()).toBe(false);
    // Turned away again at the window's end: the backoff kept growing.
    vi.advanceTimersByTime(rateLimitRemainingMs());
    noteRateLimited(null);
    expect(rateLimitRemainingMs()).toBe(2_000);

    // A success after a further quiet window's length starts it over.
    vi.advanceTimersByTime(2 * 2_000);
    noteAnswered();
    noteRateLimited(null);
    expect(rateLimitRemainingMs()).toBe(1_000);
  });

  it("ignores scattered 429s between successes", () => {
    for (let round = 0; round < 5; round += 1) {
      noteRateLimited(null);
      noteRateLimited(null);
      noteAnswered();
    }
    expect(isPageRateLimited()).toBe(false);
  });

  it("stops telling a listener that unsubscribed", () => {
    const heard: boolean[] = [];
    const unsubscribe = subscribePageRateLimit((limited) => heard.push(limited));
    unsubscribe();
    for (let refusal = 0; refusal < RATE_LIMITED_AFTER_REFUSALS; refusal += 1)
      noteRateLimited(null);
    expect(heard).toEqual([]);
  });
});

describe("reads recovered after a rate limit", () => {
  afterEach(() => resetRateLimitWindowForTests());

  it("are retried one at a time until one is refused again, and not once unregistered", async () => {
    const tried: string[] = [];
    const recovered = registerRateLimitRecovery(() => {
      tried.push("recovered");
      return Promise.resolve(false);
    });
    registerRateLimitRecovery(() => {
      tried.push("refused");
      return Promise.resolve(true);
    });
    registerRateLimitRecovery(() => {
      tried.push("after the refusal");
      return Promise.resolve(false);
    });
    expect(await runRateLimitRecoveries()).toBe(true);
    expect(tried).toEqual(["recovered", "refused"]);

    recovered();
    tried.length = 0;
    expect(await runRateLimitRecoveries()).toBe(true);
    expect(tried).toEqual(["refused"]);
  });
});

describe("closeReasonRetryAfterMs", () => {
  it("reads the wait a rate-limit close names", () => {
    expect(
      closeReasonRetryAfterMs('{"code":"rate_limited","limit":"ws_connect","retry_after_s":5}'),
    ).toBe(5_000);
  });

  it.each([
    "",
    "rate limited",
    '{"code":"load_shed"}',
    '{"retry_after_s":0}',
    '{"retry_after_s":"5"}',
  ])("names no wait for %j", (reason) => {
    expect(closeReasonRetryAfterMs(reason)).toBeNull();
  });
});
