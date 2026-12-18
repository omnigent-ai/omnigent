// Standing invariants for data that arrives incomplete or from an older server:
// server capability defaults, retained probe answers, partial lists that must
// never read as exhaustive, sidebar windows, and the UUID fallback chain.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Conversation, ConversationsPage } from "@/hooks/useConversations";
import { readPullRequestRpc } from "@/lib/pullRequestRpc";
import { readPullRequestCommitsOnHost } from "@/lib/hostPullRequestReads";
import { refreshScopeWindow, type ScopeCacheData } from "@/lib/sidebarData";
import { randomUUID } from "@/lib/randomUUID";

vi.mock("@/lib/pullRequestRpc", () => ({ readPullRequestRpc: vi.fn() }));

const UUID_V4_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? "OK" : "Error",
    headers: new Headers(),
    json: async () => body,
  } as unknown as Response;
}

describe("server capability defaults for an older or minimal probe", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
    vi.resetModules();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  async function probe(body: unknown) {
    fetchMock.mockResolvedValueOnce(jsonResponse(body));
    const { resolveServerInfo } = await import("@/lib/capabilities");
    return resolveServerInfo();
  }

  it("leaves newer feature flags off when the payload predates them", async () => {
    const info = await probe({ server_version: "0.1.0" });

    for (const flag of [
      "scheduled_task_subhour",
      "space_drafts",
      "session_rewind",
      "session_timers",
      "workflows",
      "comment_anchor_metadata",
    ] as const) {
      expect(info[flag], flag).toBe(false);
    }
    expect(info.features).toEqual({ harness_install: false });
  });

  it("keeps sharing fail-open when the payload omits the sharing fields", async () => {
    const info = await probe({});

    expect(info.sharing_mode).toBe("on");
    expect(info.public_sharing_enabled).toBe(true);
    expect(info.public_sharing_max_level).toBe("read");
    // The space listing and automations default on unless the server turns them off.
    expect(info.space_shared_listing).toBe(true);
    expect(info.automations_enabled).toBe(true);
  });

  it("reads only an explicit false as turning public sharing off", async () => {
    expect((await probe({ public_sharing_enabled: false })).public_sharing_enabled).toBe(false);
  });

  it("takes the legacy top-level harness install gate into the feature map", async () => {
    const info = await probe({ harness_install_enabled: true });

    expect(info.harness_install_enabled).toBe(true);
    expect(info.features.harness_install).toBe(true);
  });

  it("lets an explicit feature-map entry win over the legacy harness gate", async () => {
    const info = await probe({
      features: { harness_install: false },
      harness_install_enabled: true,
    });

    expect(info.features.harness_install).toBe(false);
  });

  it("drops non-boolean feature values rather than treating them as on", async () => {
    const info = await probe({ features: { reduced_ui_polling: "yes", space_drafts: true } });

    expect(info.features).toEqual({ harness_install: false, space_drafts: true });
  });

  it("inherits both smart-routing sources from smart_routing_enabled when sources are absent", async () => {
    const routing = await probe({ smart_routing_enabled: true });
    expect(routing.smart_routing_sources).toEqual({ external: true, oss: true });
  });

  it("keeps both smart-routing sources off when routing is off and sources are absent", async () => {
    const info = await probe({ smart_routing_enabled: false });
    expect(info.smart_routing_sources).toEqual({ external: false, oss: false });
  });

  it("reads each smart-routing source separately once the server names them", async () => {
    const info = await probe({
      smart_routing_enabled: true,
      smart_routing_sources: { external: true, oss: "true" },
    });
    expect(info.smart_routing_sources).toEqual({ external: true, oss: false });
  });
});

describe("a failed refresh keeps the last valid server info", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal("fetch", fetchMock);
    vi.resetModules();
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-06-01T00:00:00Z"));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it.each([
    { scenario: "a server error", failure: () => jsonResponse({}, 500) },
    { scenario: "an unauthorized answer", failure: () => jsonResponse({}, 401) },
    {
      scenario: "a network failure",
      failure: () => Promise.reject(new TypeError("network down")),
    },
  ])("keeps the prior answer through $scenario on refresh", async ({ failure }) => {
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ server_version: "1.2.3", sharing_mode: "read", space_drafts: true }),
    );
    const { resolveServerInfo, getCachedServerInfo } = await import("@/lib/capabilities");
    const good = await resolveServerInfo();
    expect(good.server_version).toBe("1.2.3");

    // Past the five-minute staleness window, so the refresh really goes to the server.
    vi.setSystemTime(new Date(Date.now() + 300_001));
    fetchMock.mockImplementationOnce(async () => failure());
    const afterFailure = await resolveServerInfo(true);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(afterFailure).toBe(good);
    expect(afterFailure.server_version).toBe("1.2.3");
    expect(afterFailure.space_drafts).toBe(true);
    expect(getCachedServerInfo()).toBe(good);
  });
});

describe("partial pull request lists are never complete", () => {
  const readRpc = vi.mocked(readPullRequestRpc);

  /** Answer the commit-list read with one host payload. */
  function answerWith(payload: unknown): void {
    readRpc.mockImplementationOnce(async () => payload as never);
  }

  function hostCommit(sha: string) {
    return {
      sha,
      title: `commit ${sha}`,
      body: null,
      author: "Reviewer",
      author_login: "reviewer",
      date: "2026-06-01T00:00:00Z",
      committed_at: "2026-06-01T00:00:00Z",
      url: `https://example.com/commit/${sha}`,
    };
  }

  beforeEach(() => {
    readRpc.mockReset();
  });

  it("reports a truncated page as incomplete even when every listed commit is valid", async () => {
    answerWith({
      data: [hostCommit("aaa111"), hostCommit("bbb222")],
      has_more: true,
      total_count: 5,
      head_sha: "head",
      base_sha: "base",
    });

    const result = await readPullRequestCommitsOnHost(
      "conv_pr",
      "https://example.com/pr/1",
      "head",
    );

    expect(result.commits.map((commit) => commit.sha)).toEqual(["aaa111", "bbb222"]);
    expect(result.total_count).toBe(5);
    expect(result.complete).toBe(false);
  });

  it("reports an untruncated page as incomplete when a malformed commit was dropped", async () => {
    answerWith({
      data: [hostCommit("aaa111"), { title: "no sha here" }, hostCommit("ccc333")],
      has_more: false,
      total_count: 3,
    });

    const result = await readPullRequestCommitsOnHost(
      "conv_pr",
      "https://example.com/pr/1",
      "head",
    );

    expect(result.commits.map((commit) => commit.sha)).toEqual(["aaa111", "ccc333"]);
    expect(result.complete).toBe(false);
  });

  it("reports a clean, untruncated page with no dropped commits as complete", async () => {
    answerWith({
      data: [hostCommit("aaa111"), hostCommit("bbb222")],
      has_more: false,
      total_count: 2,
    });

    const result = await readPullRequestCommitsOnHost(
      "conv_pr",
      "https://example.com/pr/1",
      "head",
    );

    expect(result.complete).toBe(true);
    expect(result.total_count).toBe(2);
  });

  it("never reports a total below the commits it actually returned", async () => {
    answerWith({
      data: [hostCommit("aaa111"), hostCommit("bbb222")],
      has_more: true,
      total_count: 1,
    });

    const result = await readPullRequestCommitsOnHost(
      "conv_pr",
      "https://example.com/pr/1",
      "head",
    );

    expect(result.total_count).toBe(2);
    expect(result.complete).toBe(false);
  });
});

describe("sidebar window refresh against retained pages", () => {
  const LIMIT = 2;

  function row(id: string, updatedAt: number): Conversation {
    return {
      id,
      updated_at: updatedAt,
      created_at: updatedAt,
    } as unknown as Conversation;
  }

  function page(rows: Conversation[], overrides: Partial<ConversationsPage>): ConversationsPage {
    return {
      data: rows,
      first_id: rows[0]?.id ?? null,
      last_id: rows.at(-1)?.id ?? null,
      has_more: false,
      ...overrides,
    };
  }

  /** A loaded window of five rows across two pages, with more still on the server. */
  function widenedWindow(): ScopeCacheData {
    const rows = [row("a", 100), row("b", 90), row("c", 80), row("d", 70), row("e", 60)];
    return {
      pages: [
        page(rows.slice(0, 2), { last_id: "b", has_more: true }),
        page(rows.slice(2), { last_id: "e", has_more: true }),
      ],
      pageParams: [undefined, "b"],
      windowSize: 5,
      boundary: { id: "e", updated_at: 60, created_at: 60 },
    } as unknown as ScopeCacheData;
  }

  it("keeps the older cached rows when the refresh is partial", () => {
    const incoming = page([row("a", 110), row("b", 90)], { last_id: "b", has_more: true });

    const merged = refreshScopeWindow(widenedWindow(), incoming, LIMIT);

    expect(merged.pages[0]!.data.map((item) => item.id)).toEqual(["a", "b", "c", "d", "e"]);
    expect(merged.windowSize).toBe(5);
    // The cursor stays where the widened window had it, not at the refreshed page's end.
    expect(merged.pages[0]!.has_more).toBe(true);
    expect(merged.pages[0]!.last_id).toBe("e");
    expect(merged.boundary).toEqual({ id: "e", updated_at: 60, created_at: 60 });
  });

  it("prefers the refreshed copy of a row that appears in both the page and the cache", () => {
    const incoming = page([row("a", 110), row("b", 90)], { last_id: "b", has_more: true });

    const merged = refreshScopeWindow(widenedWindow(), incoming, LIMIT);
    const refreshedA = merged.pages[0]!.data.find((item) => item.id === "a")!;

    expect(refreshedA.updated_at).toBe(110);
    expect(merged.pages[0]!.data.filter((item) => item.id === "a")).toHaveLength(1);
  });

  it("gives the same merged order when the same partial refresh is applied twice", () => {
    const incoming = page([row("b", 95), row("a", 110)], { last_id: "b", has_more: true });

    const once = refreshScopeWindow(widenedWindow(), incoming, LIMIT);
    const twice = refreshScopeWindow(once, incoming, LIMIT);

    expect(twice.pages[0]!.data.map((item) => item.id)).toEqual(
      once.pages[0]!.data.map((item) => item.id),
    );
  });

  it("replaces the window cleanly when the refresh is complete", () => {
    const incoming = page([row("x", 50)], { last_id: "x", has_more: false });

    const replaced = refreshScopeWindow(widenedWindow(), incoming, LIMIT);

    expect(replaced.pages).toHaveLength(1);
    expect(replaced.pages[0]!.data.map((item) => item.id)).toEqual(["x"]);
    expect(replaced.pages[0]!.has_more).toBe(false);
    expect(replaced.boundary).toEqual({ id: "x", updated_at: 50, created_at: 50 });
  });

  it("replaces the window when the cached window is no wider than the refresh cap", () => {
    const current = {
      pages: [page([row("a", 100), row("b", 90)], { last_id: "b", has_more: true })],
      pageParams: [undefined],
      windowSize: LIMIT,
    } as unknown as ScopeCacheData;
    const incoming = page([row("c", 40)], { last_id: "c", has_more: true });

    const replaced = refreshScopeWindow(current, incoming, LIMIT);

    expect(replaced.pages[0]!.data.map((item) => item.id)).toEqual(["c"]);
    expect(replaced.windowSize).toBe(LIMIT);
  });
});

describe("randomUUID fallback chain", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("uses the native implementation when the context provides it", () => {
    const native = vi.fn(() => "11111111-2222-4333-8444-555555555555");
    vi.stubGlobal("crypto", { randomUUID: native });

    expect(randomUUID()).toBe("11111111-2222-4333-8444-555555555555");
    expect(native).toHaveBeenCalledTimes(1);
  });

  it("builds a valid v4 from getRandomValues in an insecure context", () => {
    vi.stubGlobal("crypto", {
      getRandomValues: (bytes: Uint8Array) => bytes.fill(0xff),
    });

    expect(randomUUID()).toBe("ffffffff-ffff-4fff-bfff-ffffffffffff");
  });

  it("sets the version and variant bits on all-zero random bytes", () => {
    vi.stubGlobal("crypto", {
      getRandomValues: (bytes: Uint8Array) => bytes.fill(0),
    });

    expect(randomUUID()).toBe("00000000-0000-4000-8000-000000000000");
  });

  it("falls back to Math.random when no crypto object exists", () => {
    vi.stubGlobal("crypto", undefined);
    vi.spyOn(Math, "random").mockReturnValue(0.5);

    const value = randomUUID();

    expect(value).toBe("80808080-8080-4080-8080-808080808080");
    expect(value).toMatch(UUID_V4_PATTERN);
  });

  it.each([
    { scenario: "all-ones random bytes", fill: 0xff },
    { scenario: "mid-range random bytes", fill: 0x7a },
    { scenario: "all-zero random bytes", fill: 0x00 },
  ])("produces RFC 4122 v4 layout on $scenario", ({ fill }) => {
    vi.stubGlobal("crypto", {
      getRandomValues: (bytes: Uint8Array) => bytes.fill(fill),
    });

    expect(randomUUID()).toMatch(UUID_V4_PATTERN);
  });

  it("produces valid v4 values from the Math.random fallback across many draws", () => {
    vi.stubGlobal("crypto", undefined);
    const draws = Array.from({ length: 25 }, () => randomUUID());

    for (const value of draws) expect(value).toMatch(UUID_V4_PATTERN);
    expect(new Set(draws).size).toBeGreaterThan(20);
  });
});
