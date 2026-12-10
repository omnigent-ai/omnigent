// `authenticatedFetch` sends a write that a rate limiter refused (429) again
// once the page's rate-limit window passes, within the shared retry budget.

import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type { AuthenticatedRequestInit } from "./identity";
import type * as ThrottleWindow from "./throttleWindow";

const fetchMock = vi.fn();
/** When each request went out, in fake-clock ms. */
let sentAt: number[] = [];

function refused(retryAfter: string | null = "1"): Response {
  return new Response(JSON.stringify({ error_code: "REQUEST_LIMIT_EXCEEDED" }), {
    status: 429,
    headers: retryAfter === null ? {} : { "Retry-After": retryAfter },
  });
}

function answers(...responses: (() => Response)[]): void {
  fetchMock.mockImplementation(() => {
    sentAt.push(Date.now());
    const next = responses.length > 1 ? responses.shift()! : responses[0]!;
    return Promise.resolve(next());
  });
}

const ok = () => new Response("{}", { status: 200 });

beforeEach(() => {
  fetchMock.mockReset();
  sentAt = [];
  vi.stubGlobal("fetch", fetchMock);
  vi.resetModules();
  vi.useFakeTimers({ now: 0 });
  // No jitter spread: each backoff is its base, each wait the window plus 12.5%.
  vi.spyOn(Math, "random").mockReturnValue(0.5);
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function send(init: AuthenticatedRequestInit | undefined) {
  const { authenticatedFetch } = await import("./identity");
  const pending = authenticatedFetch("/v1/sessions/s1", init);
  await vi.runAllTimersAsync();
  return pending;
}

describe("authenticatedFetch rate-limited writes", () => {
  it("sends a refused write again after each window, and returns the answer that got through", async () => {
    answers(refused, refused, ok);

    const res = await send({ method: "PATCH", body: '{"title":"x"}' });

    expect(res.status).toBe(200);
    // Windows of 1 s, then 2 s once the retry is refused too, each waited out plus jitter.
    expect(sentAt).toEqual([0, 1_125, 3_375]);
    const bodies = fetchMock.mock.calls.map(([, init]) => (init as RequestInit).body);
    expect(bodies).toEqual(['{"title":"x"}', '{"title":"x"}', '{"title":"x"}']);
  });

  it("keeps retrying until the minute's budget is spent, then returns the last 429", async () => {
    answers(refused);

    const res = await send({ method: "POST", body: "{}" });

    expect(res.status).toBe(429);
    // The window doubles from 1 s, so the retries reach into the minute; the next
    // wait (30 s more) would end past it.
    expect(sentAt).toEqual([0, 1_125, 3_375, 7_875, 16_875, 34_875]);
  });

  it("keeps doubling its own wait when other requests' successes reset the page's window", async () => {
    // Another request getting through starts the window's backoff over; the write's own keeps growing.
    vi.doMock("./throttleWindow", async (importOriginal) => ({
      ...(await importOriginal<typeof ThrottleWindow>()),
      rateLimitWaitMs: () => 0,
    }));
    onTestFinished(() => {
      vi.doUnmock("./throttleWindow");
    });
    answers(refused);

    const res = await send({ method: "POST", body: "{}" });

    expect(res.status).toBe(429);
    // 1, 2, 4, 8 and 16 s apart; the next 30 s would end past the minute.
    expect(sentAt).toEqual([0, 1_000, 3_000, 7_000, 15_000, 31_000]);
  });

  it("doesn't shorten its next wait when another request gets through meanwhile", async () => {
    answers(refused, refused, ok);
    const { authenticatedFetch } = await import("./identity");
    const { noteAnswered } = await import("./throttleWindow");
    const pending = authenticatedFetch("/v1/sessions/s1", { method: "PATCH", body: "{}" });
    // The first window closes at 1 s; the retry is due at 1.125 s.
    await vi.advanceTimersByTimeAsync(1_100);
    // Another request (the page's health poll, say) gets through: the window's backoff starts over.
    noteAnswered();
    await vi.runAllTimersAsync();

    expect((await pending).status).toBe(200);
    // The window alone would retry 1.125 s after the second refusal (at 2.25 s); the write's own
    // backoff, doubled to 2 s, holds it to 3.125 s.
    expect(sentAt).toEqual([0, 1_125, 3_125]);
  });

  describe("a newer write replacing the same thing", () => {
    /** Answer the PATCHes with *statuses* in turn (the last repeats), recording [ms, body]. */
    function answerPatches(...statuses: number[]): [number, string][] {
      const sent: [number, string][] = [];
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        sent.push([Date.now(), String(init?.body)]);
        const status = statuses.length > 1 ? statuses.shift()! : statuses[0]!;
        return Promise.resolve(status === 429 ? refused() : new Response("{}", { status }));
      });
      return sent;
    }

    it("supersedes one waiting to retry, which then gives up without sending", async () => {
      const sent = answerPatches(429, 200);
      const { authenticatedFetch } = await import("./identity");
      const { isSupersededWrite } = await import("./supersededWrite");
      const older = authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        replaces: "session:s1:title",
        body: '{"title":"A"}',
      }).catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(500);
      const newer = authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        replaces: "session:s1:title",
        body: '{"title":"B"}',
      });
      await vi.runAllTimersAsync();

      expect((await newer).status).toBe(200);
      expect(isSupersededWrite(await older)).toBe(true);
      // A's retry, due at 1.125 s, never goes out to undo B.
      expect(sent).toEqual([
        [0, '{"title":"A"}'],
        [500, '{"title":"B"}'],
      ]);
    });

    it("leaves a refused write replacing something else to retry: a pin when the session is muted", async () => {
      const sent = answerPatches(429, 200);
      const { authenticatedFetch } = await import("./identity");
      const pin = authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        replaces: "session:s1:label:omni_pinned",
        body: '{"labels":{"omni_pinned":"1"}}',
      });
      await vi.advanceTimersByTimeAsync(500);
      await authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        replaces: "session:s1:label:omni_muted",
        body: '{"labels":{"omni_muted":"1"}}',
      });
      await vi.runAllTimersAsync();

      expect((await pin).status).toBe(200);
      expect(sent.map(([, body]) => body)).toEqual([
        '{"labels":{"omni_pinned":"1"}}',
        '{"labels":{"omni_muted":"1"}}',
        '{"labels":{"omni_pinned":"1"}}',
      ]);
    });

    it("leaves writes without a key alone: toggling two MCP servers of a host both land", async () => {
      // The servers share one URL and fields, differing only in the body's server name.
      const sent: string[] = [];
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        const { server } = JSON.parse(String(init?.body)) as { server: string };
        sent.push(server);
        return Promise.resolve(
          sent.length === 1
            ? refused()
            : new Response(JSON.stringify({ server: { name: server } }), { status: 200 }),
        );
      });
      const { setMcpServerEnabled } = await import("./mcpServerEnabledApi");
      const first = setMcpServerEnabled("host-1", {
        harness: "claude",
        server: "alpha",
        enabled: false,
      });
      await vi.advanceTimersByTimeAsync(500);
      await setMcpServerEnabled("host-1", { harness: "claude", server: "beta", enabled: false });
      await vi.runAllTimersAsync();

      expect(await first).toEqual({ name: "alpha" });
      expect(sent).toEqual(["alpha", "beta", "alpha"]);
    });

    it("drops a refused project icon change once a newer config write (removing it) lands", async () => {
      // A project's config is replaced whole, so the removal sends a config without `icon`.
      const sent: string[] = [];
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        sent.push(String(init?.body));
        return Promise.resolve(
          sent.length === 1
            ? refused()
            : new Response(JSON.stringify({ id: "p1", name: "P", config: {} }), { status: 200 }),
        );
      });
      const { updateProjectConfig } = await import("./projectsApi");
      const { isSupersededWrite } = await import("./supersededWrite");
      const iconChange = updateProjectConfig("p1", { icon: "rocket" }).catch(
        (error: unknown) => error,
      );
      await vi.advanceTimersByTimeAsync(500);
      await updateProjectConfig("p1", {});
      await vi.runAllTimersAsync();

      expect(isSupersededWrite(await iconChange)).toBe(true);
      // The icon change is never sent again to bring the icon back.
      expect(sent).toEqual(['{"config":{"icon":"rocket"}}', '{"config":{}}']);
    });

    it("stops one whose last try was in flight when the newer one went out", async () => {
      // A's first retry is held in flight while B goes out, then refused too.
      const sent: [number, string][] = [];
      let releaseRetry: (res: Response) => void = () => {};
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        sent.push([Date.now(), String(init?.body)]);
        if (sent.length === 2) {
          return new Promise<Response>((resolve) => {
            releaseRetry = resolve;
          });
        }
        return Promise.resolve(sent.length === 1 ? refused() : new Response("{}", { status: 200 }));
      });
      const { authenticatedFetch } = await import("./identity");
      const { isSupersededWrite } = await import("./supersededWrite");
      const older = authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        replaces: "session:s1:title",
        body: '{"title":"A"}',
      }).catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(1_200);
      const newer = authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        replaces: "session:s1:title",
        body: '{"title":"B"}',
      });
      await vi.advanceTimersByTimeAsync(0);
      releaseRetry(refused());
      await vi.runAllTimersAsync();

      expect((await newer).status).toBe(200);
      expect(isSupersededWrite(await older)).toBe(true);
      expect(sent.map(([, body]) => body)).toEqual([
        '{"title":"A"}',
        '{"title":"A"}',
        '{"title":"B"}',
      ]);
    });

    it("reports a write superseded while in flight as superseded, though its budget is spent", async () => {
      // A's retry is in flight when B goes out; it comes back refused with a wait past the minute.
      const sent: string[] = [];
      let releaseRetry: (res: Response) => void = () => {};
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        sent.push(String(init?.body));
        if (sent.length === 2) {
          return new Promise<Response>((resolve) => {
            releaseRetry = resolve;
          });
        }
        return Promise.resolve(sent.length === 1 ? refused() : new Response("{}", { status: 200 }));
      });
      const { authenticatedFetch } = await import("./identity");
      const { isSupersededWrite } = await import("./supersededWrite");
      const older = authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        replaces: "session:s1:title",
        body: '{"title":"A"}',
      }).catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(1_200);
      await authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        replaces: "session:s1:title",
        body: '{"title":"B"}',
      });
      releaseRetry(refused("60"));
      await vi.runAllTimersAsync();

      // Not an ordinary 429, which would make the caller roll back B.
      expect(isSupersededWrite(await older)).toBe(true);
      expect(sent).toEqual(['{"title":"A"}', '{"title":"A"}', '{"title":"B"}']);
    });

    it("keys session settings by field: a later /effort supersedes, a model change doesn't", async () => {
      const sent: string[] = [];
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        sent.push(String(init?.body));
        return Promise.resolve(
          [1, 3].includes(sent.length)
            ? refused()
            : new Response(JSON.stringify({ id: "s1", object: "conversation", items: [] }), {
                status: 200,
              }),
        );
      });
      const { updateSession } = await import("./sessionsApi");
      const { isSupersededWrite } = await import("./supersededWrite");
      // `/effort low` is refused; `/effort high` lands while it waits.
      const low = updateSession("s1", { reasoningEffort: "low" }).catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(500);
      await updateSession("s1", { reasoningEffort: "high" });
      await vi.runAllTimersAsync();
      expect(isSupersededWrite(await low)).toBe(true);
      // A refused model change isn't superseded by an effort change: it retries and lands.
      const model = updateSession("s1", { modelOverride: "gpt-5" });
      await vi.advanceTimersByTimeAsync(500);
      await updateSession("s1", { reasoningEffort: "low" });
      await vi.runAllTimersAsync();
      await model;

      expect(sent).toEqual([
        '{"reasoning_effort":"low"}',
        '{"reasoning_effort":"high"}',
        '{"model_override":"gpt-5"}',
        '{"reasoning_effort":"low"}',
        '{"model_override":"gpt-5"}',
      ]);
    });

    it("doesn't pass the key to fetch", async () => {
      answers(ok);

      await send({ method: "PATCH", body: "{}", replaces: "session:s1:title" });

      expect(fetchMock.mock.calls[0]![1]).not.toHaveProperty("replaces");
    });
  });

  it("gives up rather than wait past the minute", async () => {
    // A 40 s hint: the first retry goes at 45 s, and the next would wait until 90 s.
    answers(() => refused("40"));

    const res = await send({ method: "DELETE" });

    expect(res.status).toBe(429);
    expect(sentAt).toEqual([0, 45_000]);
  });

  it("waits once more when another 429 lengthens the page's window meanwhile", async () => {
    answers(refused, ok);
    const { authenticatedFetch } = await import("./identity");
    const { noteRateLimited } = await import("./throttleWindow");
    const pending = authenticatedFetch("/v1/sessions/s1", { method: "PATCH", body: "{}" });
    await vi.advanceTimersByTimeAsync(500);
    // Another request is refused with a 5 s hint: the window now runs to 5.5 s.
    noteRateLimited(5_000);
    await vi.runAllTimersAsync();

    expect((await pending).status).toBe(200);
    // Not at the 1.125 s first planned: only once the lengthened window (plus jitter) passed.
    expect(sentAt).toHaveLength(2);
    expect(sentAt[1]).toBeGreaterThanOrEqual(5_500);
    expect(sentAt[1]).toBeLessThan(6_100);
  });

  it("retries after that one extra wait, though the window grows again", async () => {
    answers(refused, ok);
    const { authenticatedFetch } = await import("./identity");
    const { noteRateLimited } = await import("./throttleWindow");
    const pending = authenticatedFetch("/v1/sessions/s1", { method: "PATCH", body: "{}" });
    await vi.advanceTimersByTimeAsync(500);
    noteRateLimited(5_000);
    // Lengthened again during the extra wait, to 23 s: other panels' 429s would keep doing this.
    await vi.advanceTimersByTimeAsync(2_500);
    noteRateLimited(20_000);
    await vi.runAllTimersAsync();

    expect((await pending).status).toBe(200);
    // Sent at the end of the one extra wait, not held to 23 s.
    expect(sentAt).toHaveLength(2);
    expect(sentAt[1]).toBeGreaterThanOrEqual(5_500);
    expect(sentAt[1]).toBeLessThan(6_100);
  });

  it("doesn't resend after a timer that fired late, past the minute", async () => {
    answers(refused, ok);
    const { authenticatedFetch } = await import("./identity");
    const pending = authenticatedFetch("/v1/sessions/s1", { method: "PUT", body: "{}" });
    await vi.advanceTimersByTimeAsync(0);
    // The laptop slept through the wait.
    vi.setSystemTime(61_000);
    await vi.runAllTimersAsync();

    expect((await pending).status).toBe(429);
    expect(sentAt).toEqual([0]);
  });

  it("stops waiting when the caller aborts", async () => {
    answers(refused, ok);
    const controller = new AbortController();
    const { authenticatedFetch } = await import("./identity");
    const pending = authenticatedFetch("/v1/sessions/s1", {
      method: "POST",
      body: "{}",
      signal: controller.signal,
    });
    const settled = pending.catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(500);
    controller.abort();
    await vi.runAllTimersAsync();

    expect(await settled).toMatchObject({ name: "AbortError" });
    expect(sentAt).toEqual([0]);
  });

  it.each(["GET", "HEAD", undefined])("doesn't retry a read (%s)", async (method) => {
    answers(refused, ok);

    const res = await send(method === undefined ? undefined : { method });

    expect(res.status).toBe(429);
    expect(sentAt).toEqual([0]);
  });

  it("leaves a write to a caller that retries 429s itself", async () => {
    answers(refused, ok);

    const res = await send({ method: "POST", body: "{}", retryRateLimited: false });

    expect(res.status).toBe(429);
    expect(sentAt).toEqual([0]);
  });

  it.each([403, 500, 503])("retries only a 429, not a %i", async (status) => {
    answers(() => new Response("{}", { status }), ok);

    const res = await send({ method: "POST", body: "{}" });

    expect(res.status).toBe(status);
    expect(sentAt).toEqual([0]);
  });

  it("doesn't pass its own option to fetch", async () => {
    answers(ok);

    await send({ method: "POST", body: "{}", retryRateLimited: true });

    expect(fetchMock.mock.calls[0]![1]).not.toHaveProperty("retryRateLimited");
  });
});
