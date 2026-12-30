import { beforeEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "./identity";
import {
  listSuggestions,
  applySuggestionUpdate,
  reconcileMarkAllRead,
  reconcileSuggestion,
  snoozeChoices,
  statusAfterUpdate,
  suggestionLinkTarget,
  suggestionOutcome,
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
  actions: [
    { label: "Ramp up", prompt: "Ramp it" },
    { label: 3 },
    { label: "Reply", prompt: "Go on", target: "source_session" },
    { label: "Fresh", prompt: "Start", target: "new_session" },
    { label: "Odd", prompt: "Odd", target: "somewhere_else" },
    { label: "Num", prompt: "Num", target: 7 },
  ],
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
    // Only source_session is kept as a target; anything else reads as a new session.
    expect(result.data[0].actions).toEqual([
      { label: "Ramp up", prompt: "Ramp it" },
      { label: "Reply", prompt: "Go on", target: "source_session" },
      { label: "Fresh", prompt: "Start" },
      { label: "Odd", prompt: "Odd" },
      { label: "Num", prompt: "Num" },
    ]);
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
});

describe("applySuggestionUpdate", () => {
  it("is idempotent, so re-applying a pending update over fresh pages is safe", () => {
    const pages = [page([item({ id: "a" })]), page([item({ id: "b", status: "read" })])];
    const once = applySuggestionUpdate(pages, "a", { status: "read" });
    expect(applySuggestionUpdate(once, "a", { status: "read" })).toEqual(once);
    // The same re-application over an inexact "100+" total leaves it alone.
    const capped = [page([item({ id: "a" })], { unreadCount: 100, unreadCountCapped: true })];
    const cappedOnce = applySuggestionUpdate(capped, "a", { status: "read" });
    expect(cappedOnce[0]).toMatchObject({ unreadCount: 100, unreadCountCapped: true });
    expect(applySuggestionUpdate(cappedOnce, "a", { status: "read" })).toEqual(cappedOnce);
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
  expect(statusAfterUpdate({ snoozedUntil: 1_700_000_000 })).toBe("snoozed");
  expect(statusAfterUpdate({ snoozedUntil: null })).toBe("read");
});

it.each([
  // January 2027: the 3rd is a Sunday.
  [new Date(2027, 0, 1, 16, 30), ["Jan 1, 5:30 PM", "Jan 2, 9:00 AM", "Jan 4, 9:00 AM"]],
  [new Date(2027, 0, 3, 23, 30), ["Jan 4, 12:30 AM", "Jan 4, 9:00 AM"]],
  [new Date(2027, 0, 4, 8, 0), ["Jan 4, 9:00 AM", "Jan 5, 9:00 AM", "Jan 11, 9:00 AM"]],
])("offers an hour, tomorrow and Monday from %s", (now, times) => {
  const format = (until: number) =>
    new Date(until * 1000).toLocaleString("en-US", {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
    });
  expect(snoozeChoices(now).map(({ until }) => format(until))).toEqual(times);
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
    // The already-resolved item "d" is among the marked ids: the read batch
    // must leave it dismissed rather than reopening it.
    const next = reconcileMarkAllRead(pages, {
      markedIds: ["a", "d"],
      nextCursor: null,
      firstCursor: null,
      unreadCount: 1,
      unreadCountCapped: false,
    })[0];
    // Only an unread item moves; a read item, an already-resolved item, and
    // others' items stay as they are.
    expect(next.data.map((entry) => entry.status)).toEqual(["read", "unread", "read", "dismissed"]);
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

it.each([
  ["not_now", "Dismissed", true],
  ["already_done", "Already done", true],
  ["answered", "Answered", false],
  ["withdrawn", "Withdrawn by the session", false],
  ["added_later", "Closed", false],
])("says how a %s item ended and whether it can reopen", (resolution, label, reopenable) => {
  const closed = item({ resolution: resolution as Suggestion["resolution"] });
  expect(suggestionOutcome(closed)).toEqual({ label, reopenable });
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
