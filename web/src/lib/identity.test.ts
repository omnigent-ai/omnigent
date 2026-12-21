// Unit tests for `identity.ts` — `resolveIdentity()` discovery and
// `authenticatedFetch()` header injection.
//
// `identity.ts` keeps its cached user id at module scope (the entire
// app shares one identity), so each test calls `vi.resetModules()` and
// re-imports to start from a clean slate. Otherwise tests would leak
// state into each other through the cached `currentUserId`.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as HostApi from "./host";

function mockJsonResponse(body: unknown, init?: { ok?: boolean; status?: number }): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn();
const CLIENT_KEY = expect.stringMatching(/^[0-9a-f]{32}$/);

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  vi.resetModules();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.doUnmock("./host");
  vi.doUnmock("./sessionHost");
});

describe("resolveIdentity", () => {
  it.each([
    [true, true, false],
    [false, true, false],
    [true, false, true],
    [false, false, false],
    [true, undefined, true],
    [false, undefined, false],
    [true, "loading", false],
    [false, "loading", false],
  ])(
    "preserves admin eligibility=%s with admin-view support=%s while off",
    async (eligible, supported, expectedAdmin) => {
      if (supported !== "loading") {
        fetchMock.mockResolvedValueOnce(mockJsonResponse({ admin_view: supported }));
        const { resolveServerInfo } = await import("./capabilities");
        await resolveServerInfo();
      }
      fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice", is_admin: eligible }));
      const identity = await import("./identity");
      await identity.resolveIdentity();
      document.cookie = "omnigent_admin_view=off; Path=/";
      try {
        expect(identity.getCurrentIsAdmin()).toBe(expectedAdmin);
        expect(identity.getCurrentAdminEligibility()).toBe(eligible);
      } finally {
        document.cookie = "omnigent_admin_view=; Max-Age=0; Path=/";
      }
    },
  );

  it("calls GET /v1/me and caches the user id", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice@example.com" }));
    const { resolveIdentity, getCurrentUserId } = await import("./identity");

    const userId = await resolveIdentity();

    expect(userId).toBe("alice@example.com");
    expect(getCurrentUserId()).toBe("alice@example.com");
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/me");
  });

  it("returns the cached value on subsequent calls without re-fetching", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "bob" }));
    const { resolveIdentity } = await import("./identity");

    const first = await resolveIdentity();
    const second = await resolveIdentity();

    expect(first).toBe("bob");
    expect(second).toBe("bob");
    // Critical: a second call MUST NOT hit the network. If this fires
    // twice we're paying a round-trip on every component mount.
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("dedupes concurrent calls into a single in-flight request", async () => {
    // Two callers race resolveIdentity() before the first has settled.
    // Both should resolve to the same user id from one fetch — without
    // dedupe, the cache would get populated twice and `fetch` would
    // fire twice.
    let resolveBody: ((r: Response) => void) | null = null;
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((r) => {
        resolveBody = r;
      }),
    );
    const { resolveIdentity } = await import("./identity");

    const a = resolveIdentity();
    const b = resolveIdentity();
    expect(fetchMock).toHaveBeenCalledOnce();

    resolveBody!(mockJsonResponse({ user_id: "carol" }));
    expect(await a).toBe("carol");
    expect(await b).toBe("carol");
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("returns null when the server responds with user_id: null", async () => {
    // Server signals "no auth provider configured" with user_id: null.
    // Resolution should still complete (not throw) so the app can
    // continue without sending the header.
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: null }));
    const { resolveIdentity, getCurrentUserId } = await import("./identity");

    const userId = await resolveIdentity();

    expect(userId).toBeNull();
    expect(getCurrentUserId()).toBeNull();
  });

  it("swallows network errors and resolves to null", async () => {
    // If the server is unreachable we can't block app startup. The
    // promise must resolve (not reject) and `getCurrentUserId` returns
    // null. authenticatedFetch then becomes a passthrough.
    fetchMock.mockRejectedValueOnce(new Error("network"));
    const { resolveIdentity, getCurrentUserId } = await import("./identity");

    const userId = await resolveIdentity();

    expect(userId).toBeNull();
    expect(getCurrentUserId()).toBeNull();
  });

  it("treats non-2xx as null without throwing", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 500 }));
    const { resolveIdentity } = await import("./identity");

    await expect(resolveIdentity()).resolves.toBeNull();
  });
});

describe("getIdentityStatus", () => {
  it("is unknown until a probe settles", async () => {
    const { getIdentityStatus } = await import("./identity");
    expect(getIdentityStatus()).toEqual({ kind: "unknown" });
  });

  it.each<[string, () => void, unknown]>([
    [
      "a signed-in answer",
      () => fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice" })),
      { kind: "signedIn", userId: "alice" },
    ],
    [
      "a 401",
      () => fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 401 })),
      { kind: "signedOut" },
    ],
    [
      "another refusal, such as a server without the route",
      () => fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 404 })),
      { kind: "signedOut" },
    ],
    [
      "a gateway 503",
      () => fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 503 })),
      { kind: "unreachable" },
    ],
    [
      "a network error",
      () => fetchMock.mockRejectedValueOnce(new Error("network")),
      { kind: "unreachable" },
    ],
  ])("records %s", async (_label, answer, expected) => {
    answer();
    const { getIdentityStatus, resolveIdentity } = await import("./identity");
    await resolveIdentity();
    expect(getIdentityStatus()).toEqual(expected);
  });
});

describe("resolveIdentity transient failures", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  const failWithStatus = (status: number) => () =>
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status }));

  it.each<[string, () => void]>([
    ["a network error", () => fetchMock.mockRejectedValueOnce(new Error("network"))],
    ["a gateway 503", failWithStatus(503)],
    ["a gateway 403", failWithStatus(403)],
    ["a 408", failWithStatus(408)],
    ["a 429", failWithStatus(429)],
    [
      "a 200 whose body cannot be parsed",
      () =>
        fetchMock.mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => {
            throw new SyntaxError("Unexpected end of JSON input");
          },
        } as unknown as Response),
    ],
  ])("probes again after %s instead of caching null", async (_label, failOnce) => {
    failOnce();
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice@example.com" }));
    const { resolveIdentity, getCurrentUserId } = await import("./identity");

    expect(await resolveIdentity()).toBeNull();
    expect(await resolveIdentity()).toBe("alice@example.com");
    expect(await resolveIdentity()).toBe("alice@example.com");

    expect(getCurrentUserId()).toBe("alice@example.com");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("caches a non-transient 4xx answer without probing again", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 404 }));
    const { resolveIdentity } = await import("./identity");

    expect(await resolveIdentity()).toBeNull();
    expect(await resolveIdentity()).toBeNull();

    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("caches a 401 answer even when its body is unreadable", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 401,
      json: async () => {
        throw new SyntaxError("Unexpected token <");
      },
    } as unknown as Response);
    const { resolveIdentity } = await import("./identity");

    expect(await resolveIdentity()).toBeNull();
    expect(await resolveIdentity()).toBeNull();

    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("retries in the background while a listener is subscribed", async () => {
    vi.useFakeTimers();
    fetchMock.mockRejectedValueOnce(new Error("network"));
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice@example.com" }));
    const { resolveIdentity, getCurrentUserId, subscribeIdentity } = await import("./identity");
    const listener = vi.fn();
    subscribeIdentity(listener);

    expect(await resolveIdentity()).toBeNull();
    await vi.advanceTimersByTimeAsync(1_000);

    expect(getCurrentUserId()).toBe("alice@example.com");
    expect(listener).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("backs off up to the cap and stops when the last listener leaves", async () => {
    vi.useFakeTimers();
    fetchMock.mockResolvedValue(mockJsonResponse({}, { ok: false, status: 502 }));
    const { resolveIdentity, subscribeIdentity } = await import("./identity");
    const unsubscribe = subscribeIdentity(() => {});

    await resolveIdentity();
    let calls = 1;
    // Each retry's timer exists only after the previous probe settles, so the
    // clock must advance one delay at a time.
    /* oxlint-disable no-await-in-loop */
    for (const delayMs of [1_000, 2_000, 4_000, 8_000, 16_000, 30_000, 30_000]) {
      await vi.advanceTimersByTimeAsync(delayMs - 1);
      expect(fetchMock).toHaveBeenCalledTimes(calls);
      await vi.advanceTimersByTimeAsync(1);
      expect(fetchMock).toHaveBeenCalledTimes(++calls);
    }
    /* oxlint-enable no-await-in-loop */

    unsubscribe();
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchMock).toHaveBeenCalledTimes(calls);
  });

  it("keeps the retry delay when the listener leaves before the retry runs", async () => {
    vi.useFakeTimers();
    fetchMock.mockResolvedValue(mockJsonResponse({}, { ok: false, status: 502 }));
    const { resolveIdentity, subscribeIdentity } = await import("./identity");
    const unsubscribe = subscribeIdentity(() => {});
    await resolveIdentity();

    await vi.advanceTimersByTimeAsync(500);
    unsubscribe();
    const resubscribe = subscribeIdentity(() => {});
    await vi.advanceTimersByTimeAsync(999);
    expect(fetchMock).toHaveBeenCalledOnce();
    await vi.advanceTimersByTimeAsync(1);
    expect(fetchMock).toHaveBeenCalledTimes(2);

    resubscribe();
  });

  it.each([false, true])(
    "honors backoff for direct callers with subscribed=%s",
    async (subscribed) => {
      vi.useFakeTimers();
      fetchMock.mockResolvedValue(mockJsonResponse({}, { ok: false, status: 503 }));
      const { resolveIdentity, subscribeIdentity } = await import("./identity");
      const unsubscribe = subscribed ? subscribeIdentity(() => {}) : () => {};

      await resolveIdentity();
      await resolveIdentity();
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await Promise.all(Array.from({ length: 8 }, () => resolveIdentity()));
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(1_999);
      await resolveIdentity();
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(1);
      await resolveIdentity();
      expect(fetchMock).toHaveBeenCalledTimes(3);
      unsubscribe();
    },
  );

  it("does not retry without a listener", async () => {
    vi.useFakeTimers();
    fetchMock.mockRejectedValue(new Error("network"));
    const { resolveIdentity } = await import("./identity");

    await resolveIdentity();
    await vi.advanceTimersByTimeAsync(60_000);

    expect(fetchMock).toHaveBeenCalledOnce();
  });
});

describe("getCurrentUserId", () => {
  it("returns null before resolveIdentity has been called", async () => {
    const { getCurrentUserId } = await import("./identity");
    expect(getCurrentUserId()).toBeNull();
  });
});

describe("fetchSignedInUserId", () => {
  it("asks the server each time, past the cached user", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice" }));
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "bob" }));
    const { fetchSignedInUserId, getCurrentUserId, resolveIdentity } = await import("./identity");
    await resolveIdentity();

    expect(await fetchSignedInUserId()).toBe("bob");
    expect(getCurrentUserId()).toBe("alice");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/me");
  });

  it("answers null when signed out", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 401 }));
    const { fetchSignedInUserId } = await import("./identity");

    expect(await fetchSignedInUserId()).toBeNull();
  });

  it.each<[string, () => void]>([
    ["a network error", () => fetchMock.mockRejectedValueOnce(new Error("network"))],
    [
      "a gateway 503",
      () => fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 503 })),
    ],
    [
      "a 200 whose body cannot be parsed",
      () =>
        fetchMock.mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => {
            throw new SyntaxError("Unexpected end of JSON input");
          },
        } as unknown as Response),
    ],
  ])("answers undefined (can't say) after %s", async (_label, failOnce) => {
    failOnce();
    const { fetchSignedInUserId } = await import("./identity");

    expect(await fetchSignedInUserId()).toBeUndefined();
  });

  it.each<[string, () => void]>([
    ["a request that never answers", () => fetchMock.mockReturnValueOnce(new Promise(() => {}))],
    [
      "a body that never arrives",
      () =>
        fetchMock.mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: () => new Promise(() => {}),
        } as unknown as Response),
    ],
  ])("answers undefined once %s for too long", async (_label, hangOnce) => {
    vi.useFakeTimers();
    try {
      hangOnce();
      const { fetchSignedInUserId, SIGNED_IN_TIMEOUT_MS } = await import("./identity");
      const asked = fetchSignedInUserId();
      await vi.advanceTimersByTimeAsync(SIGNED_IN_TIMEOUT_MS);
      expect(await asked).toBeUndefined();
      expect(fetchMock.mock.calls.at(-1)?.[1]?.signal?.aborted).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("resolveIdentity base-path login redirect", () => {
  let originalLocation: Location;

  beforeEach(() => {
    originalLocation = window.location;
  });

  afterEach(() => {
    Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
    delete window.__OMNIGENT_BASE_PATH__;
  });

  function mockLocation(pathname: string): void {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        pathname,
        search: "",
        href: "",
        origin: "http://localhost",
        host: "localhost",
        protocol: "http:",
      },
    });
  }

  it("redirects to the base-prefixed login URL on 401", async () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    mockLocation("/proxy/6767/c/abc");
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ user_id: null, login_url: "/login" }, { ok: false, status: 401 }),
    );
    const { resolveIdentity } = await import("./identity");

    await resolveIdentity();

    expect(window.location.href).toBe(
      `/proxy/6767/login?return_to=${encodeURIComponent("/proxy/6767/c/abc")}`,
    );
  });

  it("does not redirect when already on the base-prefixed login path", async () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    mockLocation("/proxy/6767/login");
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ user_id: null, login_url: "/login" }, { ok: false, status: 401 }),
    );
    const { resolveIdentity } = await import("./identity");

    await resolveIdentity();

    expect(window.location.href).toBe("");
  });
});

describe("authenticatedFetch", () => {
  it("injects X-Forwarded-Email header once the identity is resolved", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice" }));
    const { resolveIdentity, authenticatedFetch } = await import("./identity");
    await resolveIdentity();

    fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
    await authenticatedFetch("/v1/sessions");

    const init = fetchMock.mock.calls[1][1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(headers.get("X-Forwarded-Email")).toBe("alice");
  });

  it("does NOT inject the header when identity is unresolved", async () => {
    // Before `resolveIdentity()` runs, the cache is null. We must not
    // send `X-Forwarded-Email: null` (which the server would reject in
    // multi-user mode) — pass the request through untouched.
    const { authenticatedFetch } = await import("./identity");

    fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
    await authenticatedFetch("/v1/sessions");

    const init = fetchMock.mock.calls[0][1] as RequestInit | undefined;
    if (init?.headers) {
      const headers = new Headers(init.headers);
      expect(headers.has("X-Forwarded-Email")).toBe(false);
    }
  });

  it("preserves caller-supplied headers when injecting", async () => {
    // The caller may already pass Content-Type, Accept, etc. Those
    // must survive the merge with the auth header.
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice" }));
    const { resolveIdentity, authenticatedFetch } = await import("./identity");
    await resolveIdentity();

    fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
    await authenticatedFetch("/v1/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: "{}",
    });

    const init = fetchMock.mock.calls[1][1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(headers.get("X-Forwarded-Email")).toBe("alice");
    expect(headers.get("Content-Type")).toBe("application/json");
    expect(headers.get("Accept")).toBe("text/event-stream");
    expect(init.method).toBe("POST");
    expect(init.body).toBe("{}");
  });

  it("does not overwrite an explicit X-Forwarded-Email the caller set", async () => {
    // Edge case: a caller (test, debug tool, future explicit-impersonate
    // flow) may set X-Forwarded-Email itself. Don't clobber it — the
    // identity layer is a default, not an override.
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice" }));
    const { resolveIdentity, authenticatedFetch } = await import("./identity");
    await resolveIdentity();

    fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
    await authenticatedFetch("/v1/sessions", {
      headers: { "X-Forwarded-Email": "explicit-override" },
    });

    const init = fetchMock.mock.calls[1][1] as RequestInit;
    const headers = new Headers(init.headers);
    expect(headers.get("X-Forwarded-Email")).toBe("explicit-override");
  });

  it("forwards method, body, and signal", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice" }));
    const { resolveIdentity, authenticatedFetch } = await import("./identity");
    await resolveIdentity();

    const controller = new AbortController();
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
    await authenticatedFetch("/v1/sessions/x", {
      method: "DELETE",
      signal: controller.signal,
    });

    const init = fetchMock.mock.calls[1][1] as RequestInit;
    expect(init.method).toBe("DELETE");
    expect(init.signal).toBe(controller.signal);
  });

  it("applies pinnedRoutingKey from options without leaking it onto fetch init", async () => {
    vi.doMock("./host", () => ({
      getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
      hostFetch: fetchMock,
      isDatabricksWorkspace: vi.fn(() => true),
      isHostRoutingEnabled: vi.fn(() => true),
    }));
    const { authenticatedFetch } = await import("./identity");
    fetchMock
      .mockResolvedValueOnce(mockJsonResponse({}))
      .mockResolvedValueOnce(mockJsonResponse({}));

    await authenticatedFetch("/v1/voice/sessions", {
      method: "POST",
      pinnedRoutingKey: "host_pinned_1",
    });
    const pinnedInit = fetchMock.mock.calls[0][1] as Record<string, unknown>;
    expect(
      new Headers(pinnedInit.headers as HeadersInit).get("X-Databricks-Omnigent-Slice-Key"),
    ).toBe("host_pinned_1");
    expect("pinnedRoutingKey" in pinnedInit).toBe(false);

    await authenticatedFetch("/v1/voice/sessions/vs_1", {
      method: "DELETE",
      pinnedRoutingKey: null,
    });
    const keylessInit = fetchMock.mock.calls[1][1] as Record<string, unknown>;
    const keylessRouting = fetchMock.mock.calls[1][2] as { unkeyed?: boolean };
    expect(
      new Headers(keylessInit.headers as HeadersInit).get("X-Databricks-Omnigent-Slice-Key"),
    ).toBeNull();
    expect(keylessRouting.unkeyed).toBe(true);
  });

  describe("slice-key routing (host sharding)", () => {
    it.each([
      {
        query: "host_id=host_target&harness=claude-native&path=%2Frepo",
        mode: "host",
        expected: "host_target",
      },
      { query: "session_id=session-a", mode: "known", expected: "host_target" },
      { query: "session_id=session-a", mode: "resolve", expected: "host_target" },
      { query: "session_id=session-a", mode: "unknown", expected: CLIENT_KEY },
    ])(
      "routes unified skill discovery to its own host ($mode)",
      async ({ query, mode, expected }) => {
        vi.doUnmock("./sessionHost");
        const { setSessionHost } = await import("./sessionHost");
        setSessionHost("other-a", "host_modal");
        setSessionHost("other-b", "host_modal");
        if (mode === "known") setSessionHost("session-a", "host_target");
        vi.doMock("./host", () => ({
          getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
          hostFetch: fetchMock,
          isDatabricksWorkspace: vi.fn(() => true),
          isHostRoutingEnabled: vi.fn(() => true),
        }));
        const { authenticatedFetch, setSessionHostResolver } = await import("./identity");
        const resolve = vi.fn(async (sessionId: string) => {
          if (mode === "resolve") setSessionHost(sessionId, "host_target");
        });
        setSessionHostResolver(resolve);
        fetchMock.mockResolvedValueOnce(mockJsonResponse({ skills: [] }));
        await authenticatedFetch(`/api/2.0/omnigent/v1/skills?${query}`);
        const headers = new Headers((fetchMock.mock.calls[0][1] as RequestInit).headers);
        expect(headers.get("X-Databricks-Omnigent-Slice-Key")).toEqual(expected);
        if (mode === "resolve" || mode === "unknown") {
          expect(resolve).toHaveBeenCalledExactlyOnceWith("session-a");
        } else {
          expect(resolve).not.toHaveBeenCalled();
        }
      },
    );

    it.each([
      [false, "host_123"],
      [true, null],
    ])("keys host-scoped URLs by their host (keyless %s)", async (keyless, key) => {
      // A host proven keyless lives on the unkeyed default replica, so it must not
      // receive the client key either.
      vi.doMock("./sessionHost", () => ({
        getSessionHost: vi.fn(() => "host_123"),
        setSessionHost: vi.fn(),
        isHostKeyless: vi.fn(() => keyless),
        markHostKeyless: vi.fn(),
        clearHostKeyless: vi.fn(),
        modalHostId: vi.fn(() => null),
        resolveModalHost: vi.fn(),
        isModalHostResolved: vi.fn(() => true),
      }));
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));

      fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
      const { authenticatedFetch } = await import("./identity");

      await authenticatedFetch("/v1/hosts/host_123/runners");

      const [, init, options] = fetchMock.mock.calls[0] as [string, RequestInit, unknown];
      expect(new Headers(init.headers).get("X-Databricks-Omnigent-Slice-Key")).toBe(key);
      expect(options).toEqual({ unkeyed: keyless });
    });

    // A host demoted to keyless whose keyless request still comes back
    // wrong_replica (e.g. it re-registered keyed after an upgrade): the request
    // is valid, just misrouted, so it is re-sent once WITH the key.
    function wrongReplica(): Response {
      return {
        ok: false,
        status: 400,
        statusText: "Bad Request",
        json: async () => ({ error: { code: "wrong_replica", message: "Wrong replica." } }),
        clone: function () {
          return this;
        },
      } as unknown as Response;
    }

    async function importWithDemotedHost() {
      const clearHostKeyless = vi.fn();
      const markHostKeyless = vi.fn();
      vi.doMock("./sessionHost", () => ({
        getSessionHost: vi.fn(() => null),
        setSessionHost: vi.fn(),
        isHostKeyless: vi.fn((hostId: string) => hostId === "host_target"),
        markHostKeyless,
        clearHostKeyless,
        modalHostId: vi.fn(() => "host_modal"),
        resolveModalHost: vi.fn(),
        isModalHostResolved: vi.fn(() => true),
      }));
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));
      const { authenticatedFetch } = await import("./identity");
      const response = await authenticatedFetch("/v1/imports/local/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ host_id: "host_target", source: "all", limit: 5 }),
      });
      const keys = fetchMock.mock.calls.map((call) =>
        new Headers((call[1] as RequestInit).headers).get("X-Databricks-Omnigent-Slice-Key"),
      );
      return { response, keys, clearHostKeyless, markHostKeyless };
    }

    it("re-sends a keyless wrong_replica once with the routing key", async () => {
      fetchMock.mockResolvedValueOnce(wrongReplica());
      fetchMock.mockResolvedValueOnce(mockJsonResponse({}));

      const { response, keys, clearHostKeyless, markHostKeyless } = await importWithDemotedHost();

      // Keyless first (the host was demoted), then exactly one keyed re-send.
      expect(keys).toEqual([null, "host_target"]);
      expect(response.status).toBe(200);
      // The demotion is cleared so later requests key from the start.
      expect(clearHostKeyless).toHaveBeenCalledExactlyOnceWith("host_target");
      expect(markHostKeyless).not.toHaveBeenCalled();
    });

    it("returns the keyed re-send's wrong_replica as-is (no third attempt)", async () => {
      fetchMock.mockResolvedValueOnce(wrongReplica());
      fetchMock.mockResolvedValueOnce(wrongReplica());

      const { response, keys } = await importWithDemotedHost();

      expect(keys).toEqual([null, "host_target"]);
      expect(response.status).toBe(400);
    });

    it("does not re-send keyed after a keyed→keyless re-address also misses", async () => {
      // The keyed attempt already failed, so a keyless miss must not loop back.
      vi.doMock("./sessionHost", () => ({
        getSessionHost: vi.fn(() => null),
        setSessionHost: vi.fn(),
        isHostKeyless: vi.fn(() => false),
        markHostKeyless: vi.fn(),
        clearHostKeyless: vi.fn(),
        modalHostId: vi.fn(() => "host_modal"),
        resolveModalHost: vi.fn(),
        isModalHostResolved: vi.fn(() => true),
      }));
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));
      fetchMock.mockResolvedValueOnce(wrongReplica());
      fetchMock.mockResolvedValueOnce(wrongReplica());
      const { authenticatedFetch } = await import("./identity");

      const response = await authenticatedFetch("/v1/imports/local/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ host_id: "host_target", source: "all", limit: 5 }),
      });

      const keys = fetchMock.mock.calls.map((call) =>
        new Headers((call[1] as RequestInit).headers).get("X-Databricks-Omnigent-Slice-Key"),
      );
      expect(keys).toEqual(["host_target", null]);
      expect(response.status).toBe(400);
    });

    it("stamps the slice-key header in standalone dev against a workspace", async () => {
      // `npm run dev` pointed at a workspace URL installs no fetcher, but it's
      // still a Databricks workspace (sharded) — the VITE_DATABRICKS_WORKSPACE
      // build flag drives the key so dev traffic reaches the right replica (no
      // manual step).
      vi.stubEnv("VITE_DATABRICKS_WORKSPACE", "true");
      vi.doMock("./sessionHost", () => ({
        getSessionHost: vi.fn(() => null),
        setSessionHost: vi.fn(),
        isHostKeyless: vi.fn(() => false),
        markHostKeyless: vi.fn(),
        clearHostKeyless: vi.fn(),
        modalHostId: vi.fn(() => null),
        resolveModalHost: vi.fn(),
        isModalHostResolved: vi.fn(() => true),
      }));
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({})),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));

      fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
      const { authenticatedFetch } = await import("./identity");

      await authenticatedFetch("/v1/hosts/host_abc/runners", { method: "POST" });

      const headers = new Headers((fetchMock.mock.calls[0][1] as RequestInit).headers);
      expect(headers.get("X-Databricks-Omnigent-Slice-Key")).toBe("host_abc");
    });

    it("keys a clone by its original's host, not the modal host, and retries keyless", async () => {
      vi.doMock("./sessionHost", () => ({
        getSessionHost: vi.fn(() => null),
        setSessionHost: vi.fn(),
        isHostKeyless: vi.fn(() => false),
        markHostKeyless: vi.fn(),
        clearHostKeyless: vi.fn(),
        modalHostId: vi.fn(() => "host_modal"),
        resolveModalHost: vi.fn(),
        isModalHostResolved: vi.fn(() => true),
      }));
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));
      fetchMock.mockResolvedValueOnce(
        Response.json({ error: { code: "wrong_replica" } }, { status: 400 }),
      );
      fetchMock.mockResolvedValueOnce(mockJsonResponse({}));

      const { authenticatedFetch } = await import("./identity");
      const response = await authenticatedFetch("/v1/scheduled-tasks/task_1/clone", {
        method: "POST",
        body: JSON.stringify({ host_id: "host_task" }),
      });

      const keys = fetchMock.mock.calls.map(([, init]) =>
        new Headers((init as RequestInit).headers).get("X-Databricks-Omnigent-Slice-Key"),
      );
      expect(keys).toEqual(["host_task", null]);
      expect(fetchMock.mock.calls[1][2]).toEqual({ unkeyed: true });
      expect(response.status).toBe(200);
    });

    it("retries keyless on wrong_replica 400 response", async () => {
      const { setSessionHost } = await import("./sessionHost");
      setSessionHost("sess_xyz", "host_789");
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));

      const wrongReplicaResponse = {
        ok: false,
        status: 400,
        statusText: "Bad Request",
        json: async () => ({ error: { code: "wrong_replica" } }),
        clone: function () {
          return this;
        },
      } as unknown as Response;

      fetchMock.mockResolvedValueOnce(wrongReplicaResponse);
      fetchMock.mockResolvedValueOnce(mockJsonResponse({}));

      const { authenticatedFetch } = await import("./identity");
      const response = await authenticatedFetch("/v1/sessions/sess_xyz/resources/terminals");

      // Should retry after the wrong_replica response
      expect(fetchMock).toHaveBeenCalledTimes(2);
      // First call should have the slice key
      const firstInit = fetchMock.mock.calls[0][1] as RequestInit;
      const firstHeaders = new Headers(firstInit.headers);
      expect(firstHeaders.get("X-Databricks-Omnigent-Slice-Key")).toBe("host_789");
      // Second call (retry) should NOT have the slice key
      const secondInit = fetchMock.mock.calls[1][1] as RequestInit;
      expect(fetchMock.mock.calls[1][2]).toEqual({ unkeyed: true });
      const secondHeaders = new Headers(secondInit.headers);
      expect(secondHeaders.get("X-Databricks-Omnigent-Slice-Key")).toBeNull();
      expect(response.status).toBe(200);
    });

    it.each([200, 400, 500, 503])(
      "only drops the shared parent host key after a successful fallback (HTTP %s)",
      async (fallbackStatus) => {
        vi.doUnmock("./sessionHost");
        const { setSessionHost, setSessionParent } = await import("./sessionHost");
        setSessionHost("parent", "host_parent");
        setSessionParent("child", "parent");
        vi.doMock("./host", () => ({
          getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
          hostFetch: fetchMock,
          isDatabricksWorkspace: vi.fn(() => true),
          isHostRoutingEnabled: vi.fn(() => true),
        }));
        const { authenticatedFetch } = await import("./identity");
        fetchMock
          .mockResolvedValueOnce(
            new Response(JSON.stringify({ error: { code: "wrong_replica" } }), { status: 400 }),
          )
          .mockResolvedValueOnce(
            new Response(
              JSON.stringify(
                fallbackStatus === 200
                  ? { queued: true }
                  : { error: { code: "runner_unavailable" } },
              ),
              { status: fallbackStatus },
            ),
          )
          .mockResolvedValue(mockJsonResponse({ queued: true }));

        const response = await authenticatedFetch("/v1/sessions/child/events", {
          method: "POST",
          body: JSON.stringify({ type: "message", data: { content: "side question" } }),
        });
        expect(response.status).toBe(fallbackStatus);
        await authenticatedFetch("/v1/sessions/child/events", {
          method: "POST",
          body: JSON.stringify({ type: "retry_session" }),
        });
        await authenticatedFetch("/v1/sessions/parent/events", {
          method: "POST",
          body: JSON.stringify({ type: "message", data: { content: "main question" } }),
        });

        const subsequentKey = fallbackStatus === 200 ? null : "host_parent";
        expect(
          fetchMock.mock.calls.map(([, init]) =>
            new Headers((init as RequestInit).headers).get("X-Databricks-Omnigent-Slice-Key"),
          ),
        ).toEqual(["host_parent", null, subsequentKey, subsequentKey]);
      },
    );

    it.each([
      "/v1/sessions?limit=50",
      "/v1/sessions?project_id=proj_1",
      "/v1/projects/proj_1",
      "/health?session_ids=a",
      "/v1/sessions/projects",
      "/v1/sessions/orchestrated",
      "/v1/sessions/updates",
    ])("keys host-less %s by the per-client key when there is no modal host", async (url) => {
      // Without a key the request would route by workspace id, putting every
      // host-less read from the workspace on one replica.
      vi.doUnmock("./sessionHost");
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));
      const { authenticatedFetch, setSessionHostResolver } = await import("./identity");
      const resolve = vi.fn(async () => {});
      setSessionHostResolver(resolve);
      fetchMock.mockResolvedValue(mockJsonResponse({}));

      await authenticatedFetch(url);
      await authenticatedFetch(url);

      const keys = fetchMock.mock.calls.map(([, init]) =>
        new Headers((init as RequestInit).headers).get("X-Databricks-Omnigent-Slice-Key"),
      );
      expect(keys[0]).toMatch(/^[0-9a-f]{32}$/);
      expect(keys[1]).toBe(keys[0]);
      expect(resolve).not.toHaveBeenCalled();
    });

    it("keys Factory settings by project in a workspace", async () => {
      vi.stubEnv("VITE_DATABRICKS_WORKSPACE", "true");
      const { getFactorySettings } = await import("./factoryApi");
      fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
      await getFactorySettings("proj_1");
      const headers = new Headers(fetchMock.mock.calls[0][1].headers);
      expect(headers.get("X-Databricks-Omnigent-Slice-Key")).toBe("proj_1");
    });

    it("keys project reads and discovery-publishing writes by the modal host", async () => {
      vi.doUnmock("./sessionHost");
      const { resolveModalHost, setSessionHost } = await import("./sessionHost");
      setSessionHost("session-a", "host_modal");
      resolveModalHost(["host_modal"]);
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));
      const { authenticatedFetch } = await import("./identity");
      fetchMock.mockResolvedValue(mockJsonResponse({}));

      // These writes publish projects_changed / session_added on their replica,
      // which only the updates stream keyed by the same modal host receives.
      await authenticatedFetch("/v1/sessions/projects");
      await authenticatedFetch("/v1/projects/proj_1", {
        method: "PATCH",
        body: JSON.stringify({ config: { host_id: "host_project", icon: "folder" } }),
      });
      await authenticatedFetch("/v1/scheduled-tasks/task_1/run", { method: "POST" });
      await authenticatedFetch("/v1/scheduled-tasks", { method: "POST", body: "{}" });
      // A task edit or create naming a connected host is validated on that host's replica.
      await authenticatedFetch("/v1/scheduled-tasks/task_1", {
        method: "PATCH",
        body: JSON.stringify({ name: "Renamed", host_id: "host_task", workspace: "/repo" }),
      });

      const keys = fetchMock.mock.calls.map(([, init]) =>
        new Headers((init as RequestInit).headers).get("X-Databricks-Omnigent-Slice-Key"),
      );
      expect(keys).toEqual(["host_modal", "host_modal", "host_modal", "host_modal", "host_task"]);

      const project = "/v1/projects/proj_1";
      const requests = [
        ["GET", "/factory", "proj_1"],
        ["POST", "/tickets/ticket_1/comments", "proj_1"],
        ["PATCH", "/factory/session-defaults", "host_modal"],
        ["PUT", "/factory/identities/role_1/placement", "host_modal"],
        ["POST", "/identities/role_1/session", "host_modal"],
      ];
      await Promise.all(
        requests.map(([method, path]) => authenticatedFetch(project + path, { method })),
      );
      for (const [, path, expected] of requests) {
        const init = fetchMock.mock.calls.find(([url]) => url === project + path)?.[1];
        const headers = new Headers(init?.headers);
        expect(headers.get("X-Databricks-Omnigent-Slice-Key"), path).toBe(expected);
      }
    });

    it("keys a session sub-path with an unknown host by the client key", async () => {
      vi.doUnmock("./sessionHost");
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));
      const { authenticatedFetch } = await import("./identity");
      fetchMock.mockResolvedValueOnce(mockJsonResponse({}));

      await authenticatedFetch("/v1/sessions/sess_unknown/items");

      const headers = new Headers((fetchMock.mock.calls[0][1] as RequestInit).headers);
      expect(headers.get("X-Databricks-Omnigent-Slice-Key")).toEqual(CLIENT_KEY);
    });

    it.each(["import", "bundle", "hostless_bundle"])(
      "keys %s by its own destination",
      async (kind) => {
        // Requests route by their own host_id, never the modal host; hostless
        // creates need no particular replica and carry the client key.
        vi.doMock("./sessionHost", () => ({
          getSessionHost: vi.fn(() => null),
          setSessionHost: vi.fn(),
          isHostKeyless: vi.fn(() => false),
          markHostKeyless: vi.fn(),
          clearHostKeyless: vi.fn(),
          modalHostId: vi.fn(() => "host_modal"),
          resolveModalHost: vi.fn(),
          isModalHostResolved: vi.fn(() => true),
        }));
        vi.doMock("./host", () => ({
          getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
          hostFetch: fetchMock,
          isDatabricksWorkspace: vi.fn(() => true),
          isHostRoutingEnabled: vi.fn(() => true),
        }));

        fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
        const { authenticatedFetch } = await import("./identity");

        const metadata =
          kind === "hostless_bundle" ? { host_type: "managed" } : { host_id: "host_target" };
        const bundle = new FormData();
        bundle.append("metadata", JSON.stringify(metadata));
        await authenticatedFetch(kind === "import" ? "/v1/imports/local/stream" : "/v1/sessions", {
          method: "POST",
          body: kind === "import" ? JSON.stringify(metadata) : bundle,
        });

        const headers = new Headers((fetchMock.mock.calls[0][1] as RequestInit).headers);
        expect(headers.get("X-Databricks-Omnigent-Slice-Key")).toEqual(
          kind === "hostless_bundle" ? CLIENT_KEY : "host_target",
        );
      },
    );

    it.each([
      ["fork", { host_type: "managed", host_id: "host_fork" }, "host_fork"],
      ["fork", { host_type: "managed" }, CLIENT_KEY],
      ["fork", {}, "host_source"],
      ["managed-host", { host_id: "host_sandbox" }, "host_sandbox"],
      ["managed-host", {}, CLIENT_KEY],
    ])("keys a managed %s only by the new host it names (%j)", async (route, body, key) => {
      // A managed fork's or move's launch runs on the replica it lands on, so
      // it must land where its own new host will connect (the client key without an
      // id), never on the source's; any other fork keeps the source's key.
      const { setSessionHost, resolveModalHost } = await import("./sessionHost");
      setSessionHost("conv_src", "host_source");
      resolveModalHost(["host_modal"]);
      vi.doMock("./host", () => ({
        getOmnigentHostConfig: vi.fn(() => ({ fetcher: () => fetch })),
        hostFetch: fetchMock,
        isDatabricksWorkspace: vi.fn(() => true),
        isHostRoutingEnabled: vi.fn(() => true),
      }));

      fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
      const { authenticatedFetch } = await import("./identity");

      await authenticatedFetch(`/v1/sessions/conv_src/${route}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });

      const headers = new Headers((fetchMock.mock.calls[0][1] as RequestInit).headers);
      expect(headers.get("X-Databricks-Omnigent-Slice-Key")).toEqual(key);
    });
  });
});

describe("OSS host routing", () => {
  beforeEach(() => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
  });

  it("resolves a cold session's host before sending a runner request", async () => {
    const { setSessionHost } = await import("./sessionHost");
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ host_id: "host_oss" }));
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
    const { authenticatedFetch, setSessionHostResolver } = await import("./identity");
    setSessionHostResolver(async (id) => {
      const response = await authenticatedFetch(`/v1/sessions/${id}`);
      const session = await response.json();
      setSessionHost(id, session.host_id);
    });

    await authenticatedFetch("/v1/sessions/sess_oss/resources/terminals");

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/sess_oss");
    const headers = new Headers((fetchMock.mock.calls[1][1] as RequestInit).headers);
    expect(headers.get("X-Databricks-Omnigent-Slice-Key")).toBe("host_oss");
  });

  it("retries a failed OSS host lookup on the next request", async () => {
    const { setSessionHost } = await import("./sessionHost");
    const { authenticatedFetch, setSessionHostResolver } = await import("./identity");
    const resolve = vi
      .fn()
      .mockRejectedValueOnce(new Error("Server restarting"))
      .mockImplementationOnce(async (id: string) => setSessionHost(id, "host_oss"));
    setSessionHostResolver(resolve);
    fetchMock.mockImplementation(async (_url, init: RequestInit) =>
      new Headers(init.headers).get("X-Databricks-Omnigent-Slice-Key") === "host_oss"
        ? Response.json({})
        : Response.json({ error: { code: "wrong_replica" } }, { status: 400 }),
    );

    const url = "/v1/sessions/sess_oss/resources/terminals";
    expect((await authenticatedFetch(url)).status).toBe(400);
    expect((await authenticatedFetch(url)).status).toBe(200);
    expect(resolve).toHaveBeenCalledTimes(2);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("remembers a successful hostless OSS lookup", async () => {
    const { authenticatedFetch, setSessionHostResolver } = await import("./identity");
    const resolve = vi.fn(async () => {});
    setSessionHostResolver(resolve);
    fetchMock.mockResolvedValue(Response.json({}));

    const url = "/v1/sessions/sess_oss/resources/terminals";
    expect((await authenticatedFetch(url)).status).toBe(200);
    expect((await authenticatedFetch(url)).status).toBe(200);
    expect(resolve).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("keeps the host key when a rollout temporarily returns wrong_replica", async () => {
    const { setSessionHost, isHostKeyless } = await import("./sessionHost");
    setSessionHost("sess_oss", "host_oss");
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ error: { code: "wrong_replica" } }, { ok: false, status: 400 }),
    );
    const { authenticatedFetch } = await import("./identity");

    const response = await authenticatedFetch("/v1/sessions/sess_oss/resources/terminals");

    expect(response.status).toBe(400);
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(isHostKeyless("host_oss")).toBe(false);
    const headers = new Headers((fetchMock.mock.calls[0][1] as RequestInit).headers);
    expect(headers.get("X-Databricks-Omnigent-Slice-Key")).toBe("host_oss");
  });
});

describe("getCurrentAuthorId", () => {
  it("returns a resolved real identity for self-attribution", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice@example.com" }));
    const { resolveIdentity, getCurrentAuthorId } = await import("./identity");
    await resolveIdentity();
    expect(getCurrentAuthorId()).toBe("alice@example.com");
  });

  it("returns null for the single-user 'local' sentinel", async () => {
    // /v1/me returns "local" when auth is disabled; it is not a distinct
    // actor, so optimistic bubbles must stay unlabeled (no "local" flash).
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "local" }));
    const { resolveIdentity, getCurrentAuthorId } = await import("./identity");
    await resolveIdentity();
    expect(getCurrentAuthorId()).toBeNull();
  });

  it("returns null before identity resolves", async () => {
    const { getCurrentAuthorId } = await import("./identity");
    // No resolveIdentity() call: cache is still null, so no label.
    expect(getCurrentAuthorId()).toBeNull();
  });
});

// The login redirect is a once-per-document side effect. An unauthenticated
// page load produces a BURST of 401s (the shell mounts ~8 ungated queries) and
// every one reaches the redirect branch in `authenticatedFetch`. Re-assigning
// `location.href` per failure piled up navigations to a page the browser was
// already headed to; these tests pin it at exactly one.
describe("login redirect", () => {
  const ORIGIN = "https://app.example.com";
  let hrefWrites: string[];
  let originalLocation: Location;

  function stubLocation(pathname: string, search: string) {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        origin: ORIGIN,
        pathname,
        search,
        set href(value: string) {
          hrefWrites.push(value);
        },
        get href() {
          return hrefWrites[hrefWrites.length - 1] ?? `${ORIGIN}${pathname}`;
        },
      },
    });
  }

  beforeEach(() => {
    // The slice-key tests above `vi.doMock("./host")` with a truthy `fetcher`,
    // and doMock registrations outlive `vi.resetModules()`. Left in place, the
    // embedded-host guard short-circuits the entire 401 redirect branch and
    // these tests pass no matter what the code does. Same for ./sessionHost,
    // and for the workspace env stub that turns on slice-key routing.
    vi.doUnmock("./host");
    vi.doUnmock("./sessionHost");
    vi.unstubAllEnvs();

    hrefWrites = [];
    originalLocation = window.location;
    stubLocation("/", "");
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: originalLocation,
    });
  });

  it("redirects once for a whole burst of 401s", async () => {
    // /v1/me 401s with a login page (accounts / OIDC), then eight queries land
    // 401 behind it — the shape of a real logged-out page load.
    fetchMock.mockResolvedValue(
      mockJsonResponse({ user_id: null, login_url: "/login" }, { ok: false, status: 401 }),
    );
    const { resolveIdentity, authenticatedFetch, isLoginRedirectPending } =
      await import("./identity");

    await resolveIdentity();
    await Promise.all(
      Array.from({ length: 8 }, () => authenticatedFetch("/v1/sessions?limit=100")),
    );

    expect(hrefWrites).toEqual(["/login?return_to=%2F"]);
    expect(isLoginRedirectPending()).toBe(true);
  });

  it("preserves the originating path in return_to", async () => {
    stubLocation("/c/abc", "?tab=diff");
    fetchMock.mockResolvedValue(
      mockJsonResponse({ user_id: null, login_url: "/auth/login" }, { ok: false, status: 401 }),
    );
    const { resolveIdentity } = await import("./identity");

    await resolveIdentity();

    expect(hrefWrites).toEqual(["/auth/login?return_to=%2Fc%2Fabc%3Ftab%3Ddiff"]);
  });

  it("never redirects in header mode, where there is no login page", async () => {
    // login_url null → the proxy owns identity, so a stray 401 must surface to
    // the caller instead of bouncing the user to a phantom form.
    fetchMock.mockResolvedValue(mockJsonResponse({ user_id: null }, { ok: false, status: 401 }));
    const { resolveIdentity, authenticatedFetch, isLoginRedirectPending } =
      await import("./identity");

    await resolveIdentity();
    const res = await authenticatedFetch("/v1/hosts");

    expect(hrefWrites).toEqual([]);
    expect(isLoginRedirectPending()).toBe(false);
    expect(res.status).toBe(401);
  });

  it("leaves an embedded host in control when a recovered probe requires login", async () => {
    vi.doMock("./host", async (importOriginal) => ({
      ...(await importOriginal<typeof HostApi>()),
      getOmnigentHostConfig: () => ({ fetcher: fetchMock }),
      hostFetch: fetchMock,
    }));
    fetchMock.mockRejectedValueOnce(new Error("offline"));
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ user_id: null, login_url: "/auth/login" }, { ok: false, status: 401 }),
    );
    const { resolveIdentity, isLoginRedirectPending } = await import("./identity");

    await resolveIdentity();
    await resolveIdentity();

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(hrefWrites).toEqual([]);
    expect(isLoginRedirectPending()).toBe(false);
  });

  it("reports no pending redirect for an authenticated load", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ user_id: "alice" }));
    const { resolveIdentity, isLoginRedirectPending } = await import("./identity");

    await resolveIdentity();

    expect(isLoginRedirectPending()).toBe(false);
    expect(hrefWrites).toEqual([]);
  });
});

describe("isSignInExpired", () => {
  const redirected = { ok: false, status: 0, type: "opaqueredirect", headers: new Headers() };
  const maintenancePage = {
    ok: true,
    status: 200,
    type: "basic",
    headers: new Headers({ "content-type": "text/html; charset=utf-8" }),
  };

  it.each([
    ["a redirect to a login page", redirected],
    ["a 401", { ok: false, status: 401, type: "basic", headers: new Headers() }],
    ["a 403", { ok: false, status: 403, type: "basic", headers: new Headers() }],
  ])(
    "reports an expired sign-in for %s, probing without following redirects",
    async (_label, answer) => {
      fetchMock.mockResolvedValueOnce(answer);
      const { isSignInExpired } = await import("./identity");

      await expect(isSignInExpired()).resolves.toBe(true);
      expect(fetchMock.mock.calls[0]).toEqual([
        "/v1/me",
        expect.objectContaining({ redirect: "manual" }),
      ]);
    },
  );

  it.each([
    ["a network failure", new TypeError("Failed to fetch")],
    ["a JSON answer", mockJsonResponse({ user_id: "alice" })],
    ["a 200 maintenance page", maintenancePage],
  ])("reads %s as not expired, so the caller keeps retrying", async (_label, answer) => {
    if (answer instanceof Error) fetchMock.mockRejectedValueOnce(answer);
    else fetchMock.mockResolvedValueOnce(answer);
    const { isSignInExpired } = await import("./identity");

    await expect(isSignInExpired()).resolves.toBe(false);
  });
});
