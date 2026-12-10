import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { observeServerResponse } from "./serverRestart";
import {
  RATE_LIMIT_BASE_MS,
  RATE_LIMIT_MAX_MS,
  RATE_LIMIT_WAIT_JITTER,
  RETRY_AFTER_MAX_MS,
  closeReasonRetryAfterMs,
  noteAnswered,
  noteIfUserBlocked,
  noteRateLimited,
  rateLimitWaitMs,
  resetRateLimitWindowForTests,
  subscribeUserBlocked,
  USER_BLOCKED_DETAIL,
  userBlocked,
  userBlockedMessage,
  userBlockedResponse,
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

describe("a ban", () => {
  beforeEach(() => resetRateLimitWindowForTests());
  afterEach(() => resetRateLimitWindowForTests());

  const forbidden = (body: unknown) =>
    new Response(JSON.stringify(body), {
      status: 403,
      headers: { "content-type": "application/json" },
    });

  it.each([
    ["today's detail text", { detail: USER_BLOCKED_DETAIL }, USER_BLOCKED_DETAIL],
    [
      "the user_blocked code",
      { error: { code: "user_blocked", message: "Paused by an administrator." } },
      "Paused by an administrator.",
    ],
    ["the code without a message", { error: { code: "user_blocked" } }, USER_BLOCKED_DETAIL],
  ])("is recognized by %s", (_label, body, message) => {
    expect(userBlockedMessage(body)).toBe(message);
  });

  it.each([
    ["a plain 403", { detail: "Forbidden" }],
    ["another error code", { error: { code: "forbidden", message: "No access." } }],
    ["a body that isn't an object", "Forbidden"],
  ])("is not read into %s", (_label, body) => {
    expect(userBlockedMessage(body)).toBeNull();
  });

  it("blocks the page once the server confirms a ban 403, showing the server's message", async () => {
    const listener = vi.fn();
    subscribeUserBlocked(listener);
    const confirm = vi.fn(async () => forbidden({ detail: USER_BLOCKED_DETAIL }));

    await noteIfUserBlocked(
      forbidden({ error: { code: "user_blocked", message: "A runner's own text." } }),
      confirm,
    );
    await noteIfUserBlocked(forbidden({ detail: USER_BLOCKED_DETAIL }), confirm);

    expect(confirm).toHaveBeenCalledOnce();
    expect(userBlocked()).toBe(USER_BLOCKED_DETAIL);
    expect(listener).toHaveBeenCalledExactlyOnceWith(USER_BLOCKED_DETAIL);
    const answer = userBlockedResponse();
    expect(answer?.status).toBe(403);
    expect(userBlockedMessage(await answer?.json())).toBe(USER_BLOCKED_DETAIL);
  });

  it("doesn't block on a ban 403 the server doesn't confirm", async () => {
    const confirm = vi.fn(async () => new Response("{}", { status: 200 }));

    await noteIfUserBlocked(
      forbidden({ error: { code: "user_blocked", message: "Forged by a runner." } }),
      confirm,
    );

    expect(confirm).toHaveBeenCalledOnce();
    expect(userBlocked()).toBeNull();
  });

  it("leaves a plain 403 to its usual handling", async () => {
    const confirm = vi.fn();

    await noteIfUserBlocked(forbidden({ detail: "Forbidden" }), confirm);

    expect(confirm).not.toHaveBeenCalled();
    expect(userBlocked()).toBeNull();
    expect(userBlockedResponse()).toBeNull();
  });

  it("checks a ban 403 the page observes against the user's own record", async () => {
    const fetchSpy = vi
      .spyOn(globalThis, "fetch")
      .mockResolvedValue(forbidden({ detail: USER_BLOCKED_DETAIL }));

    await observeServerResponse(async () => forbidden({ detail: USER_BLOCKED_DETAIL }));

    await vi.waitFor(() => expect(userBlocked()).toBe(USER_BLOCKED_DETAIL));
    expect(fetchSpy).toHaveBeenCalledExactlyOnceWith(
      "/v1/me",
      expect.objectContaining({ redirect: "manual" }),
    );
  });
});
