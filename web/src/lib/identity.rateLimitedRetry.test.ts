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
/** A session-settings PATCH's answer, as the server sends it. */
const sessionAnswer = () =>
  new Response(JSON.stringify({ id: "s1", agent_id: "a1", status: "idle", items: [] }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });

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
  const pending = authenticatedFetch(
    "/v1/sessions/s1",
    init === undefined ? undefined : { retryRateLimited: true, ...init },
  );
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

  it("keeps retrying through the minute, with a last try at its edge, then returns the last 429", async () => {
    answers(refused);

    const res = await send({ method: "POST", body: "{}" });

    expect(res.status).toBe(429);
    // The window doubles from 1 s, so the retries reach into the minute; the next
    // wait (30 s more) would end past it, so the last try comes at its edge, 59 s.
    expect(sentAt).toEqual([0, 1_125, 3_375, 7_875, 16_875, 34_875, 59_000]);
  });

  it("lands on the last try at the minute's edge when the limit lifts just before it", async () => {
    answers(refused, refused, refused, refused, refused, refused, ok);

    const res = await send({ method: "PATCH", body: '{"title":"x"}' });

    expect(res.status).toBe(200);
    expect(sentAt.at(-1)).toBe(59_000);
    expect(sentAt).toHaveLength(7);
  });

  it("makes its last try at the edge when another 429 stretches the page's window past it", async () => {
    // A 40 s hint: the first retry is due at 45 s, the window plus its jitter.
    answers(() => refused("40"));
    const { authenticatedFetch } = await import("./identity");
    const { noteRateLimited } = await import("./throttleWindow");
    const pending = authenticatedFetch("/v1/sessions/s1", {
      method: "PATCH",
      retryRateLimited: true,
      body: "{}",
    });
    await vi.advanceTimersByTimeAsync(1_000);
    // Another panel's 429 stretches the window to 61 s, so waiting it out once more after
    // 45 s would end past the minute. The write's own 40 s hint has passed by then.
    noteRateLimited(60_000);
    await vi.runAllTimersAsync();

    expect((await pending).status).toBe(429);
    expect(sentAt).toEqual([0, 59_000]);
  });

  it("doesn't make its last try after a timer that fired late, past the minute", async () => {
    answers(refused);
    const { authenticatedFetch } = await import("./identity");
    const pending = authenticatedFetch("/v1/sessions/s1", {
      method: "PATCH",
      retryRateLimited: true,
      body: "{}",
    });
    // The retry at 34.875 s is refused too, and the last try is set for the edge, 59 s.
    await vi.advanceTimersByTimeAsync(35_000);
    // The laptop slept through it.
    vi.setSystemTime(61_000);
    await vi.runAllTimersAsync();

    expect((await pending).status).toBe(429);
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
    // 1, 2, 4, 8 and 16 s apart; the next 30 s would end past the minute, so the last
    // try comes at its edge.
    expect(sentAt).toEqual([0, 1_000, 3_000, 7_000, 15_000, 31_000, 59_000]);
  });

  it("doesn't shorten its next wait when another request gets through meanwhile", async () => {
    answers(refused, refused, ok);
    const { authenticatedFetch } = await import("./identity");
    const { noteAnswered } = await import("./throttleWindow");
    const pending = authenticatedFetch("/v1/sessions/s1", {
      method: "PATCH",
      retryRateLimited: true,
      body: "{}",
    });
    // The first window closes at 1 s; the retry is due at 1.125 s.
    await vi.advanceTimersByTimeAsync(1_100);
    // Another request (the page's health poll, say) gets through inside the window.
    noteAnswered();
    await vi.runAllTimersAsync();

    expect((await pending).status).toBe(200);
    // That success doesn't start the page's backoff over, so the second refusal doubles the
    // window: 2.25 s with its jitter, to 3.375 s, past the write's own doubled 2 s (3.125 s).
    expect(sentAt).toEqual([0, 1_125, 3_375]);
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
        retryRateLimited: true,
        replaces: "session:s1:title",
        body: '{"title":"A"}',
      }).catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(500);
      const newer = authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        retryRateLimited: true,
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
        retryRateLimited: true,
        replaces: "session:s1:label:omni_pinned",
        body: '{"labels":{"omni_pinned":"1"}}',
      });
      await vi.advanceTimersByTimeAsync(500);
      await authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        retryRateLimited: true,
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

    it.each([
      // A success that arrives after B's would otherwise paint A's older value over B.
      ["a 200", (resolve: (res: Response) => void) => resolve(new Response("{}", { status: 200 }))],
      ["a 500", (resolve: (res: Response) => void) => resolve(new Response("{}", { status: 500 }))],
      [
        "a network failure",
        (_resolve: (res: Response) => void, reject: (error: unknown) => void) =>
          reject(new TypeError("Failed to fetch")),
      ],
    ] as const)(
      "reports a superseded retry that then answers with %s as superseded",
      async (_answer, failRetry) => {
        // A's retry is in flight when B goes out and lands, then answers some other way than a 429.
        const sent: string[] = [];
        let settleRetry: () => void = () => {};
        fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
          sent.push(String(init?.body));
          if (sent.length === 2) {
            return new Promise<Response>((resolve, reject) => {
              settleRetry = () => failRetry(resolve, reject);
            });
          }
          return Promise.resolve(
            sent.length === 1 ? refused() : new Response("{}", { status: 200 }),
          );
        });
        const { authenticatedFetch } = await import("./identity");
        const { isSupersededWrite } = await import("./supersededWrite");
        const older = authenticatedFetch("/v1/sessions/s1", {
          method: "PATCH",
          retryRateLimited: true,
          replaces: "session:s1:title",
          body: '{"title":"A"}',
        }).catch((error: unknown) => error);
        await vi.advanceTimersByTimeAsync(1_200);
        await authenticatedFetch("/v1/sessions/s1", {
          method: "PATCH",
          retryRateLimited: true,
          replaces: "session:s1:title",
          body: '{"title":"B"}',
        });
        settleRetry();
        await vi.runAllTimersAsync();

        // Not an ordinary answer, which would roll B back or paint A over it.
        expect(isSupersededWrite(await older)).toBe(true);
      },
    );

    it("doesn't let a superseded retry's 429 take the newer write's wait, so a third write still stops it", async () => {
      // A's retry is in flight when B goes out and is refused; A's retry then comes back 429 too.
      const sent: string[] = [];
      let answerRetry: (res: Response) => void = () => {};
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        const body = String(init?.body);
        sent.push(body);
        if (body === '{"title":"C"}') return Promise.resolve(new Response("{}", { status: 200 }));
        if (sent.length === 2) {
          return new Promise<Response>((resolve) => {
            answerRetry = resolve;
          });
        }
        return Promise.resolve(refused());
      });
      const { authenticatedFetch } = await import("./identity");
      const { isSupersededWrite } = await import("./supersededWrite");
      const write = (title: string) =>
        authenticatedFetch("/v1/sessions/s1", {
          method: "PATCH",
          retryRateLimited: true,
          replaces: "session:s1:title",
          body: JSON.stringify({ title }),
        });
      const older = write("A").catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(1_200);
      let settled: unknown = "pending";
      const newer = write("B").then(
        (res) => {
          settled = res;
        },
        (error: unknown) => {
          settled = error;
        },
      );
      await vi.advanceTimersByTimeAsync(10);
      answerRetry(refused());
      await vi.advanceTimersByTimeAsync(10);

      // C replaces B while B waits; B gives up at once instead of waiting out its own backoff.
      await write("C");
      await vi.advanceTimersByTimeAsync(10);
      expect(isSupersededWrite(settled)).toBe(true);
      expect(isSupersededWrite(await older)).toBe(true);
      await vi.runAllTimersAsync();
      await newer;
      expect(sent).toEqual(['{"title":"A"}', '{"title":"A"}', '{"title":"B"}', '{"title":"C"}']);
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
        retryRateLimited: true,
        replaces: "session:s1:title",
        body: '{"title":"A"}',
      }).catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(1_200);
      const newer = authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        retryRateLimited: true,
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
        retryRateLimited: true,
        replaces: "session:s1:title",
        body: '{"title":"A"}',
      }).catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(1_200);
      await authenticatedFetch("/v1/sessions/s1", {
        method: "PATCH",
        retryRateLimited: true,
        replaces: "session:s1:title",
        body: '{"title":"B"}',
      });
      releaseRetry(refused("60"));
      await vi.runAllTimersAsync();

      // Not an ordinary 429, which would make the caller roll back B.
      expect(isSupersededWrite(await older)).toBe(true);
      expect(sent).toEqual(['{"title":"A"}', '{"title":"A"}', '{"title":"B"}']);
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
    const pending = authenticatedFetch("/v1/sessions/s1", {
      method: "PATCH",
      retryRateLimited: true,
      body: "{}",
    });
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
    const pending = authenticatedFetch("/v1/sessions/s1", {
      method: "PATCH",
      retryRateLimited: true,
      body: "{}",
    });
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
    const pending = authenticatedFetch("/v1/sessions/s1", {
      method: "PUT",
      retryRateLimited: true,
      body: "{}",
    });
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
      retryRateLimited: true,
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

  it("leaves a project board sign-off to the person: one try, then the 429", async () => {
    answers(refused, ok);
    const { approveTicketSignOff } = await import("./factoryApi");

    const outcome = approveTicketSignOff("p1", "k1", { key: "risk-ok", snapshot: "s" }).catch(
      (error: unknown) => error,
    );
    await vi.runAllTimersAsync();

    expect(await outcome).toMatchObject({ status: 429 });
    expect(sentAt).toEqual([0]);
  });

  it("sends other project board edits once: a refused assignee change isn't resent", async () => {
    // Unkeyed, a late resend could undo a newer pick made after the panel remounted.
    answers(refused, ok);
    const { updateTicket } = await import("./factoryApi");

    const outcome = updateTicket("p1", "k1", {
      add_labels: [{ key: "assignee", value: "Reviewer" }],
    }).catch((error: unknown) => error);
    await vi.runAllTimersAsync();

    expect(await outcome).toMatchObject({ status: 429 });
    expect(sentAt).toEqual([0]);
  });

  it("drops a waiting project board stage move that a newer move of the ticket replaced", async () => {
    // The board's drag and the ticket panel's picker each send the same stage PATCH.
    const sent: [number, string][] = [];
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      sent.push([Date.now(), String(init?.body)]);
      return Promise.resolve(sent.length === 1 ? refused() : ok());
    });
    const { updateTicket } = await import("./factoryApi");
    const { isSupersededWrite } = await import("./supersededWrite");

    const older = updateTicket("p1", "k1", { stage_id: "done" }).catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(500);
    const newer = updateTicket("p1", "k1", { stage_id: "in_progress" });
    await vi.runAllTimersAsync();

    await expect(newer).resolves.toEqual({});
    expect(isSupersededWrite(await older)).toBe(true);
    // The older move's retry never goes out to move the ticket back.
    expect(sent).toEqual([
      [0, '{"stage_id":"done"}'],
      [500, '{"stage_id":"in_progress"}'],
    ]);
  });

  it("retries the writes the rate-limit sweep covered", async () => {
    // Each swept action's write is refused once, then let through: it must be sent twice.
    const sends = new Map<string, number>();
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const request = `${init?.method ?? "GET"} ${String(input)}`;
      if (request === "GET /v1/projects/p3") {
        return Promise.resolve(Response.json({ id: "p3", config: { factory: { enabled: true } } }));
      }
      const count = (sends.get(request) ?? 0) + 1;
      sends.set(request, count);
      return Promise.resolve(count === 1 ? refused() : new Response("{}", { status: 200 }));
    });
    const conversations = await import("@/hooks/useConversations");
    const sessions = await import("./sessionsApi");
    const projects = await import("./projectsApi");
    const tasks = await import("./scheduledTasksApi");
    const agents = await import("./agentsApi");
    const titles = await import("./sessionTitleInstructionsApi");
    const files = await import("./filesApi");
    const board = await import("./factoryApi");
    const swept: [string, () => Promise<unknown>][] = [
      ["PATCH /v1/sessions/s1", () => conversations.renameConversation("s1", "T")],
      ["DELETE /v1/sessions/s2", () => conversations.deleteConversation("s2")],
      ["POST /v1/sessions/s3/fork", () => sessions.forkSession("s3", {})],
      [
        "POST /v1/sessions/s4/elicitations/e1/resolve",
        () => sessions.approve("s4", "e1", { action: "accept" }),
      ],
      // As the New project button sends it; an on-demand create inside a move doesn't retry.
      [
        "POST /v1/projects",
        () => projects.createProject("P", undefined, false, { retryRateLimited: true }),
      ],
      ["DELETE /v1/projects/p2", () => projects.deleteProject("p2")],
      // The ticket-cleanup preview a project delete waits on.
      [
        "POST /v1/projects/p3/tickets:delete-all?dry_run=true",
        () => projects.deleteProjectTickets("p3", true),
      ],
      // A project board's ticket comment, stage move and new ticket.
      ["POST /v1/projects/p4/tickets/k1/comments", () => board.commentOnTicket("p4", "k1", "Hi")],
      [
        "PATCH /v1/projects/p4/tickets/k2",
        () => board.updateTicket("p4", "k2", { stage_id: "done" }),
      ],
      [
        "POST /v1/projects/p4/tickets",
        () => board.createTicket("p4", { title: "New", description: "" }),
      ],
      ["DELETE /v1/scheduled-tasks/t1", () => tasks.deleteScheduledTask("t1")],
      ["POST /v1/scheduled-tasks/t2/run", () => tasks.runScheduledTaskNow("t2")],
      ["PATCH /v1/scheduled-tasks/t3", () => tasks.updateScheduledTask("t3", { state: "paused" })],
      ["POST /v1/agents", () => agents.installAgentBundle(new File(["x"], "a.tgz"))],
      [
        "PUT /v1/settings/session-title-instructions",
        () => titles.saveSessionTitleInstructions("x"),
      ],
      [
        "POST /v1/sessions/s5/resources/files",
        () => files.uploadFile("s5", new File(["x"], "a.txt")),
      ],
      // A model, effort or permission-mode switch.
      ["PATCH /v1/sessions/s6", () => sessions.updateSession("s6", { modelOverride: "gpt-5" })],
    ];

    for (const [, write] of swept) {
      const pending = write().catch(() => undefined);
      // eslint-disable-next-line no-await-in-loop -- one write at a time, its retry included
      await vi.runAllTimersAsync();
      // eslint-disable-next-line no-await-in-loop -- the write's outcome
      await pending;
    }

    const counts = Object.fromEntries(swept.map(([request]) => [request, sends.get(request) ?? 0]));
    expect(counts).toEqual(Object.fromEntries(swept.map(([request]) => [request, 2])));
  });

  it("leaves writes that don't opt in to main's behavior: one try, then the 429", async () => {
    answers(refused);
    const { createProject, updateProjectConfig } = await import("./projectsApi");
    const { setMcpServerEnabled } = await import("./mcpServerEnabledApi");
    const { updateScheduledTask } = await import("./scheduledTasksApi");

    const outcomes = await Promise.allSettled([
      updateProjectConfig("p1", { icon: "rocket" }),
      setMcpServerEnabled("host-1", { harness: "claude", server: "alpha", enabled: false }),
      // An automation edit sets many fields with no one key to supersede it by.
      updateScheduledTask("t9", { name: "Edited" }),
      // A create on demand, as a move to a new project makes it.
      createProject("Q"),
    ]);
    await vi.runAllTimersAsync();

    // Each is refused and fails as on main; none of them is sent twice.
    expect(outcomes.map((outcome) => outcome.status)).toEqual(Array(4).fill("rejected"));
    expect(sentAt).toHaveLength(4);
  });

  it("keeps a waiting session-settings change when a different setting changes meanwhile", async () => {
    const sent: string[] = [];
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      sent.push(String(init?.body));
      return Promise.resolve(sent.length === 1 ? refused() : sessionAnswer());
    });
    const { updateSession } = await import("./sessionsApi");

    const model = updateSession("s1", { modelOverride: "model-a" });
    await vi.advanceTimersByTimeAsync(500);
    await updateSession("s1", { reasoningEffort: "high" });
    await vi.runAllTimersAsync();

    // The effort change lands first, and the model change still retries and lands after it.
    await expect(model).resolves.toMatchObject({ id: "s1" });
    expect(sent).toEqual([
      '{"model_override":"model-a"}',
      '{"reasoning_effort":"high"}',
      '{"model_override":"model-a"}',
    ]);
  });

  it.each([
    ["the same setting", { modelOverride: "model-b" }, '{"model_override":"model-b"}'],
    // Turning routing on also clears the model, so it replaces a waiting model pick...
    [
      "a change that also sets it",
      { costControlModeOverride: "on" as const, modelOverride: null },
      '{"model_override":"default","cost_control_mode_override":"on"}',
    ],
  ])(
    "supersedes a waiting model change with a newer write of %s",
    async (_case, newer, newerBody) => {
      const sent: [number, string][] = [];
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        sent.push([Date.now(), String(init?.body)]);
        return Promise.resolve(sent.length === 1 ? refused() : sessionAnswer());
      });
      const { updateSession } = await import("./sessionsApi");
      const { isSupersededWrite } = await import("./supersededWrite");

      const older = updateSession("s1", { modelOverride: "model-a" }).catch(
        (error: unknown) => error,
      );
      await vi.advanceTimersByTimeAsync(500);
      await expect(updateSession("s1", newer)).resolves.toMatchObject({ id: "s1" });
      await vi.runAllTimersAsync();

      expect(isSupersededWrite(await older)).toBe(true);
      // model-a's retry, due at 1.125 s, never goes out to undo the newer write.
      expect(sent).toEqual([
        [0, '{"model_override":"model-a"}'],
        [500, newerBody],
      ]);
    },
  );

  it("supersedes a waiting change of several settings with a newer change of any of them", async () => {
    // ...and a model pick replaces a waiting "routing on", so its late retry can't clear the pick.
    const sent: string[] = [];
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      sent.push(String(init?.body));
      return Promise.resolve(sent.length === 1 ? refused() : sessionAnswer());
    });
    const { updateSession } = await import("./sessionsApi");
    const { isSupersededWrite } = await import("./supersededWrite");

    const routing = updateSession("s1", {
      costControlModeOverride: "on",
      modelOverride: null,
    }).catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(500);
    await updateSession("s1", { modelOverride: "model-x" });
    await vi.runAllTimersAsync();

    expect(isSupersededWrite(await routing)).toBe(true);
    expect(sent).toEqual([
      '{"model_override":"default","cost_control_mode_override":"on"}',
      '{"model_override":"model-x"}',
    ]);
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
