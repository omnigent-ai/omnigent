import { beforeEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "./identity";
import {
  applySuggestionUpdate,
  listSuggestions,
  markAllSuggestionsRead,
  reconcileMarkAllRead,
  reconcileSuggestion,
  statusAfterUpdate,
  suggestionLinkTarget,
  suggestionPreview,
  unreadCountText,
  updateSuggestion,
  type Suggestion,
  type SuggestionPage,
} from "./proactiveInbox";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));

const mockFetch = vi.mocked(authenticatedFetch);

function response(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const wire = {
  id: "sug_1",
  kind: "followup",
  title: "Ramp up",
  body_md: "Body",
  links: [{ type: "pr", ref: "https://github.com/acme/app/pull/7" }],
  actions: [{ label: "Ramp up", prompt: "Ramp it" }, { label: 3 }],
  media: [{ type: "chart", chart: { version: 1 } }, { type: 3 }, "x"],
  source_session_id: "sess",
  status: "unread",
  resolution: "none",
  created_at: 10,
};

function item(overrides: Partial<Suggestion> = {}): Suggestion {
  return {
    id: "a",
    kind: "info",
    title: "t",
    bodyMd: "b",
    links: [],
    actions: [],
    media: [],
    sourceSessionId: "s",
    agentId: "agent",
    status: "unread",
    resolution: "none",
    createdAt: 1,
    ...overrides,
  };
}

function page(data: Suggestion[], overrides: Partial<SuggestionPage> = {}): SuggestionPage {
  return { data, nextCursor: null, unreadCount: 1, unreadCountCapped: false, ...overrides };
}

describe("API calls", () => {
  beforeEach(() => mockFetch.mockReset());

  it("lists one page of open suggestions with the cursor and unread count", async () => {
    mockFetch.mockResolvedValue(
      response({
        data: [wire],
        next_cursor: "10:abc",
        unread_count: 100,
        unread_count_capped: true,
      }),
    );

    const result = await listSuggestions(null);

    expect(mockFetch.mock.calls[0][0]).toBe("/v1/inbox/items?limit=50&status=unread&status=read");
    expect(result).toMatchObject({
      nextCursor: "10:abc",
      unreadCount: 100,
      unreadCountCapped: true,
    });
    expect(result.data[0]).toMatchObject({ id: "sug_1", bodyMd: "Body", sourceSessionId: "sess" });
    expect(result.data[0].actions).toEqual([{ label: "Ramp up", prompt: "Ramp it" }]);
    // Blocks without a string type are dropped; the rest pass through for their renderer.
    expect(result.data[0].media).toEqual([{ type: "chart", chart: { version: 1 } }]);
  });

  it("asks for the next page of one status", async () => {
    mockFetch.mockResolvedValue(response({ data: [], next_cursor: null, unread_count: 0 }));

    const { signal } = new AbortController();
    const result = await listSuggestions("10:abc", ["unread"], signal);

    expect(mockFetch.mock.calls[0][0]).toBe(
      "/v1/inbox/items?limit=50&status=unread&after=10%3Aabc",
    );
    expect(mockFetch.mock.calls[0][1]?.signal).toBe(signal);
    expect(result.unreadCountCapped).toBe(false);
  });

  it.each([
    [{ status: "read" as const }, { status: "read" }],
    [
      { resolution: "action_taken" as const, resolutionAction: 1 },
      { resolution: "action_taken", resolution_action: 1 },
    ],
    [{ resolution: "not_now" as const }, { resolution: "not_now" }],
  ])("patches %j as %j", async (update, body) => {
    mockFetch.mockResolvedValue(response({ ...wire, status: "done" }));

    await updateSuggestion("sug_1", update);

    const [url, init] = mockFetch.mock.calls[0];
    expect(url).toBe("/v1/inbox/items/sug_1");
    expect(init).toMatchObject({ method: "PATCH", body: JSON.stringify(body) });
  });

  it.each([
    [null, null, false, {}],
    ["agent_x", "5:abc", false, { agent_id: "agent_x", after: "5:abc" }],
    [null, null, true, { dismiss: true }],
    ["agent_x", "5:abc", true, { agent_id: "agent_x", after: "5:abc", dismiss: true }],
  ])(
    "marks one batch (agent %s, after %s, dismiss %s) as %j",
    async (agentId, after, dismiss, body) => {
      mockFetch.mockResolvedValue(
        response({ marked_ids: ["a", "b"], next_cursor: "1:b", unread_count: 0 }),
      );

      const result = await markAllSuggestionsRead(agentId, after, dismiss);

      expect(mockFetch.mock.calls[0][0]).toBe("/v1/inbox/items/mark-read");
      expect(mockFetch.mock.calls[0][1]).toMatchObject({
        method: "POST",
        body: JSON.stringify(body),
      });
      expect(result).toEqual({
        markedIds: ["a", "b"],
        nextCursor: "1:b",
        unreadCount: 0,
        unreadCountCapped: false,
      });
    },
  );
});

describe("applySuggestionUpdate", () => {
  const pages = [page([item({ id: "a" })]), page([item({ id: "b", status: "read" })])];

  it("counts a read on every page and keeps the item listed", () => {
    const next = applySuggestionUpdate(pages, "a", { status: "read" });
    expect(next.map((p) => p.unreadCount)).toEqual([0, 0]);
    expect(next[0].data[0].status).toBe("read");
  });

  it("drops resolved items", () => {
    expect(applySuggestionUpdate(pages, "b", { resolution: "already_done" })[1].data).toEqual([]);
    const next = applySuggestionUpdate(pages, "a", {
      resolution: "action_taken",
      resolutionAction: 0,
    });
    expect(next[0].data).toEqual([]);
    expect(next[0].unreadCount).toBe(0);
  });

  it("is idempotent, so re-applying a pending update over fresh pages is safe", () => {
    const once = applySuggestionUpdate(pages, "a", { status: "read" });
    expect(applySuggestionUpdate(once, "a", { status: "read" })).toEqual(once);
  });

  it("leaves a capped count as the server sent it", () => {
    const capped = [page([item()], { unreadCount: 100, unreadCountCapped: true })];
    expect(applySuggestionUpdate(capped, "a", { status: "read" })[0].unreadCount).toBe(100);
  });
});

describe("reconcileSuggestion", () => {
  const reply = (saved: Suggestion, unreadCount: number) => ({
    item: saved,
    unreadCount,
    unreadCountCapped: false,
  });

  it("replaces an open item and takes the server's unread total", () => {
    const pages = [page([item({ id: "a" })])];
    const next = reconcileSuggestion(
      pages,
      reply(item({ id: "a", status: "read", title: "new" }), 0),
    );
    expect(next[0].data[0]).toMatchObject({ status: "read", title: "new" });
    expect(next[0].unreadCount).toBe(0);
  });

  it("drops a resolved item, and sets the total even where the cache lacks the item", () => {
    const pages = [page([item({ id: "a" })])];
    expect(
      reconcileSuggestion(pages, reply(item({ id: "a", status: "dismissed" }), 0))[0],
    ).toMatchObject({ data: [], unreadCount: 0 });
    // The total is the viewer's, so a list whose pages stop before the item still moves.
    expect(
      reconcileSuggestion(pages, reply(item({ id: "z", status: "dismissed" }), 4))[0],
    ).toMatchObject({ data: pages[0].data, unreadCount: 4 });
  });
});

it("maps resolutions to statuses like the server", () => {
  expect(statusAfterUpdate({ resolution: "none" })).toBe("read");
  expect(statusAfterUpdate({ resolution: "already_done" })).toBe("done");
  expect(statusAfterUpdate({ resolution: "action_taken", resolutionAction: 0 })).toBe("done");
  expect(statusAfterUpdate({ resolution: "useful" })).toBe("dismissed");
  expect(statusAfterUpdate({ status: "unread" })).toBe("unread");
});

it("shows a capped count with a plus", () => {
  expect(unreadCountText(100, true)).toBe("100+");
  expect(unreadCountText(7, false)).toBe("7");
});

describe("reconcileMarkAllRead", () => {
  const pages = [
    page([
      item({ id: "a" }),
      item({ id: "b", agentId: "other" }),
      item({ id: "c", status: "read" }),
      item({ id: "d", status: "dismissed" }),
    ]),
  ];

  it("reads the items the batch marked and takes the server's total", () => {
    const next = reconcileMarkAllRead(pages, {
      markedIds: ["a"],
      nextCursor: null,
      unreadCount: 1,
      unreadCountCapped: false,
    })[0];
    // Only an unread item moves; a read item, an already-resolved item, and
    // others' items stay as they are.
    expect(next.data.map((entry) => entry.status)).toEqual(["read", "unread", "read", "dismissed"]);
    expect(next.unreadCount).toBe(1);
  });

  it("drops the items the batch dismissed and takes the server's total", () => {
    const next = reconcileMarkAllRead(
      pages,
      { markedIds: ["a", "c"], nextCursor: null, unreadCount: 1, unreadCountCapped: false },
      true,
    )[0];
    // Dismissed items leave the open list; the untouched items stay.
    expect(next.data.map((entry) => entry.id)).toEqual(["b", "d"]);
    expect(next.unreadCount).toBe(1);
  });
});

describe("suggestionLinkTarget", () => {
  it("routes sessions inside the app", () => {
    expect(suggestionLinkTarget({ type: "session", ref: "sess 1" })).toEqual({
      kind: "session",
      path: "/c/sess%201",
    });
  });

  it("allows only web links", () => {
    expect(suggestionLinkTarget({ type: "pr", ref: "https://github.com/acme/app/pull/7" })).toEqual(
      { kind: "external", href: "https://github.com/acme/app/pull/7" },
    );
    // Like the server: an explicit scheme, a host, and no credentials.
    expect(suggestionLinkTarget({ type: "pr", ref: "github.com/acme/app/pull/7" })).toBeNull();
    expect(suggestionLinkTarget({ type: "url", ref: "https://user:pw@example.com/" })).toBeNull();
    expect(suggestionLinkTarget({ type: "url", ref: "https://user@example.com/" })).toBeNull();
    expect(suggestionLinkTarget({ type: "url", ref: "ftp://example.com/" })).toBeNull();
    expect(suggestionLinkTarget({ type: "url", ref: "javascript:alert(1)" })).toBeNull();
    expect(suggestionLinkTarget({ type: "url", ref: "data:text/html,x" })).toBeNull();
    expect(suggestionLinkTarget({ type: "url", ref: "https://[" })).toBeNull();
    expect(suggestionLinkTarget({ type: "url", ref: " " })).toBeNull();
  });
});

describe("suggestionPreview", () => {
  it("uses the first non-empty line without markdown markers", () => {
    expect(suggestionPreview("\n## Heading\nmore")).toBe("Heading");
    expect(suggestionPreview("- item")).toBe("item");
    expect(suggestionPreview("x".repeat(10), 5)).toBe("xxxx…");
    expect(suggestionPreview("")).toBe("");
  });

  it("keeps leading characters that only look like markers", () => {
    // A hyphen or "N." not followed by whitespace is content, not a list or
    // heading marker, so dropping it would corrupt the preview.
    expect(suggestionPreview("-10% drop in signups")).toBe("-10% drop in signups");
    expect(suggestionPreview("3.5 hours until the deploy window")).toBe(
      "3.5 hours until the deploy window",
    );
    expect(suggestionPreview("-5°C tonight")).toBe("-5°C tonight");
    // Real markers (followed by a space) are still stripped.
    expect(suggestionPreview("1. First item")).toBe("First item");
    expect(suggestionPreview("> quoted")).toBe("quoted");
    // A marker-only line (thematic break) still collapses and is skipped.
    expect(suggestionPreview("---\nActual content")).toBe("Actual content");
  });
});
