// With `transient_write_retries` on, `authenticatedFetch` sends a write that names what it
// replaces again after a 502, 503, 504 or a lost connection, on the 429 retry budget.
// Writes without a key, and every write with the feature off, get one try as before.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as Capabilities from "./capabilities";
import type { AuthenticatedRequestInit } from "./identity";

const transient = { on: true };

vi.mock("./capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof Capabilities>()),
  transientWriteRetriesEnabled: () => transient.on,
}));

const fetchMock = vi.fn();
/** When each request went out, in fake-clock ms. */
let sentAt: number[] = [];

type Answer = () => Response | "lost";

function answers(...next: Answer[]): void {
  fetchMock.mockImplementation(() => {
    sentAt.push(Date.now());
    const answer = (next.length > 1 ? next.shift()! : next[0]!)();
    return answer === "lost"
      ? Promise.reject(new TypeError("Failed to fetch"))
      : Promise.resolve(answer);
  });
}

const status = (code: number) => () => new Response("bad gateway", { status: code });
const lost: Answer = () => "lost";
const ok = () => new Response("{}", { status: 200 });

const RENAME: AuthenticatedRequestInit = {
  method: "PATCH",
  retryRateLimited: true,
  replaces: "session:s1:title",
  body: '{"title":"x"}',
};

beforeEach(() => {
  transient.on = true;
  fetchMock.mockReset();
  sentAt = [];
  vi.stubGlobal("fetch", fetchMock);
  vi.resetModules();
  vi.useFakeTimers({ now: 0 });
  // No jitter spread: with no rate-limit window open, each wait is its backoff.
  vi.spyOn(Math, "random").mockReturnValue(0.5);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

/** Send *init*, run every timer, and settle to the response or the thrown error. */
async function send(init: AuthenticatedRequestInit): Promise<Response | unknown> {
  const { authenticatedFetch } = await import("./identity");
  const pending = authenticatedFetch("/v1/sessions/s1", init).catch((error: unknown) => error);
  await vi.runAllTimersAsync();
  return pending;
}

describe("authenticatedFetch transient write retries", () => {
  it.each([502, 503, 504])(
    "rides out a %i on a write that names what it replaces, on the 429 backoff",
    async (code) => {
      answers(status(code), status(code), ok);

      const res = (await send(RENAME)) as Response;

      expect(res.status).toBe(200);
      expect(sentAt).toEqual([0, 1_000, 3_000]);
    },
  );

  it("waits out a 503's Retry-After before each retry, not only the backoff", async () => {
    const unavailable = () =>
      new Response("unavailable", { status: 503, headers: { "Retry-After": "10" } });
    answers(unavailable, unavailable, ok);

    const res = (await send(RENAME)) as Response;

    expect(res.status).toBe(200);
    expect(sentAt).toEqual([0, 10_000, 20_000]);
  });

  it("rides out a lost connection on a write that names what it replaces", async () => {
    answers(lost, lost, ok);

    const res = (await send(RENAME)) as Response;

    expect(res.status).toBe(200);
    expect(sentAt).toEqual([0, 1_000, 3_000]);
  });

  it("returns the last 502 once the minute's budget is spent, after a last try at its edge", async () => {
    answers(status(502));

    const res = (await send(RENAME)) as Response;

    expect(res.status).toBe(502);
    expect(sentAt).toEqual([0, 1_000, 3_000, 7_000, 15_000, 31_000, 59_000]);
  });

  it("throws the lost connection once the budget is spent", async () => {
    answers(lost);

    const error = await send(RENAME);

    expect(error).toBeInstanceOf(TypeError);
    expect(sentAt).toHaveLength(7);
  });

  it("never sends a write without a key again after a 502 or a lost connection", async () => {
    answers(status(502), ok);
    const res = (await send({ method: "POST", retryRateLimited: true, body: "{}" })) as Response;
    expect(res.status).toBe(502);
    expect(sentAt).toEqual([0]);

    sentAt = [];
    answers(lost, ok);
    const error = await send({ method: "POST", retryRateLimited: true, body: "{}" });
    expect(error).toBeInstanceOf(TypeError);
    expect(sentAt).toEqual([0]);
  });

  it("gives a keyed write that isn't replay-safe one try on a 502 or a lost connection", async () => {
    const unsafe = { ...RENAME, replaySafe: false };
    answers(status(502), ok);
    const res = (await send(unsafe)) as Response;
    expect(res.status).toBe(502);
    expect(sentAt).toEqual([0]);

    sentAt = [];
    answers(lost, ok);
    const error = await send(unsafe);
    expect(error).toBeInstanceOf(TypeError);
    expect(sentAt).toEqual([0]);
  });

  it("still retries a 429 on a keyed write that isn't replay-safe", async () => {
    answers(status(429), ok);

    const res = (await send({ ...RENAME, replaySafe: false })) as Response;

    expect(res.status).toBe(200);
    expect(sentAt).toHaveLength(2);
  });

  it("gives a keyed write one try on a 502 or a lost connection with the feature off", async () => {
    transient.on = false;
    answers(status(502), ok);
    const res = (await send(RENAME)) as Response;
    expect(res.status).toBe(502);
    expect(sentAt).toEqual([0]);

    sentAt = [];
    answers(lost, ok);
    const error = await send(RENAME);
    expect(error).toBeInstanceOf(TypeError);
    expect(sentAt).toEqual([0]);
  });

  it.each([
    ["a 502", status(502)],
    ["a lost connection", lost],
  ])("doesn't send again after %s once the feature turns off during the wait", async (_, first) => {
    answers(first, ok);
    const { authenticatedFetch } = await import("./identity");
    const pending = authenticatedFetch("/v1/sessions/s1", RENAME).catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(500);
    transient.on = false;
    await vi.runAllTimersAsync();

    const outcome = await pending;
    if (first === lost) expect(outcome).toBeInstanceOf(TypeError);
    else expect((outcome as Response).status).toBe(502);
    expect(sentAt).toEqual([0]);
  });

  it("keeps retrying a 429 after the feature turns off", async () => {
    const refused = () => new Response("{}", { status: 429, headers: { "Retry-After": "1" } });
    answers(refused, ok);
    const { authenticatedFetch } = await import("./identity");
    const pending = authenticatedFetch("/v1/sessions/s1", RENAME);
    await vi.advanceTimersByTimeAsync(500);
    transient.on = false;
    await vi.runAllTimersAsync();

    expect((await pending).status).toBe(200);
    expect(sentAt).toHaveLength(2);
  });

  it("doesn't retry a 500 or a 4xx", async () => {
    for (const code of [500, 400, 404]) {
      sentAt = [];
      answers(status(code), ok);
      // eslint-disable-next-line no-await-in-loop -- one status at a time
      const res = (await send(RENAME)) as Response;
      expect(res.status).toBe(code);
      expect(sentAt).toEqual([0]);
    }
  });

  it("lets a newer write to the same field supersede one waiting out a 502", async () => {
    const sent: [number, string][] = [];
    const statuses = [502, 200];
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      sent.push([Date.now(), String(init?.body)]);
      const code = statuses.length > 1 ? statuses.shift()! : statuses[0]!;
      return Promise.resolve(new Response("{}", { status: code }));
    });
    const { authenticatedFetch } = await import("./identity");
    const { isSupersededWrite } = await import("./supersededWrite");
    const older = authenticatedFetch("/v1/sessions/s1", {
      ...RENAME,
      body: '{"title":"A"}',
    }).catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(500);
    const newer = authenticatedFetch("/v1/sessions/s1", { ...RENAME, body: '{"title":"B"}' });
    await vi.runAllTimersAsync();

    expect((await newer).status).toBe(200);
    expect(isSupersededWrite(await older)).toBe(true);
    // A's retry, due at 1 s, never goes out to undo B.
    expect(sent).toEqual([
      [0, '{"title":"A"}'],
      [500, '{"title":"B"}'],
    ]);
  });

  it("stops waiting when the caller aborts", async () => {
    answers(status(502));
    const controller = new AbortController();
    const { authenticatedFetch } = await import("./identity");
    const pending = authenticatedFetch("/v1/sessions/s1", {
      ...RENAME,
      signal: controller.signal,
    }).catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(500);
    controller.abort(new DOMException("aborted", "AbortError"));
    await vi.runAllTimersAsync();

    expect(await pending).toBeInstanceOf(DOMException);
    expect(sentAt).toEqual([0]);
  });
});

describe("updateSession transient write retries", () => {
  /** Send *updates* through the real `updateSession`, run every timer, and settle. */
  async function update(updates: Record<string, unknown>): Promise<void> {
    const { updateSession } = await import("./sessionsApi");
    const pending = updateSession("s1", updates).catch(() => undefined);
    await vi.runAllTimersAsync();
    await pending;
  }

  it.each([
    ["a 502", status(502)],
    ["a lost connection", lost],
  ])("never sends a live model change again after %s", async (_label, failure) => {
    answers(failure, ok);

    await update({ modelOverride: "gpt-5" });

    expect(sentAt).toEqual([0]);
  });

  it.each([
    ["a 502", status(502)],
    ["a lost connection", lost],
  ])("never sends a live approval-mode change again after %s", async (_label, failure) => {
    answers(failure, ok);

    await update({ codexApprovalMode: "full-access" });

    expect(sentAt).toEqual([0]);
  });

  it.each([
    ["a silent model change", { modelOverride: "gpt-5", silent: true }],
    ["a silent approval-mode change", { codexApprovalMode: "full-access", silent: true }],
    ["another setting", { costControlModeOverride: "on" }],
  ])("rides out a 502 on %s", async (_label, updates) => {
    answers(status(502), ok);

    await update(updates);

    expect(sentAt).toEqual([0, 1_000]);
  });
});
