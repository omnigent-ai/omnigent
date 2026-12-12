// The Inbox Pull requests list's client: the page request it sends, how it reads a reply,
// and which failures it treats as "not on this server" or worth retrying.
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "./apiError";
import { authenticatedFetch } from "./identity";
import {
  isInboxPullRequestsUnsupported,
  listInboxPullRequests,
  retryInboxPullRequests,
} from "./inboxPullRequestsApi";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));

const mockFetch = vi.mocked(authenticatedFetch);

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

afterEach(() => {
  vi.clearAllMocks();
});

describe("listInboxPullRequests", () => {
  it("asks for one page, archived sessions only when told to, after the given cursor", async () => {
    // Catches the archived toggle or the cursor never reaching the server.
    mockFetch.mockResolvedValue(jsonResponse({ object: "list", data: [] }));
    await listInboxPullRequests({ includeArchived: false, after: null });
    expect(mockFetch.mock.calls[0]![0]).toBe("/v1/inbox/pull-requests?limit=50");
    mockFetch.mockResolvedValue(jsonResponse({ object: "list", data: [] }));
    await listInboxPullRequests({ includeArchived: true, after: "c/1+2" });
    expect(mockFetch.mock.calls[1]![0]).toBe(
      "/v1/inbox/pull-requests?limit=50&include_archived=true&after=c%2F1%2B2",
    );
  });

  it("reads a reply missing the optional fields as a last page with nothing pending", async () => {
    // Catches a missing or empty cursor being read as more to load.
    mockFetch.mockResolvedValue(jsonResponse({ data: [] }));
    expect(await listInboxPullRequests({ includeArchived: false, after: null })).toEqual({
      data: [],
      next_cursor: null,
      refresh_pending: false,
    });
    mockFetch.mockResolvedValue(jsonResponse({ data: [], next_cursor: "" }));
    expect(
      (await listInboxPullRequests({ includeArchived: false, after: null })).next_cursor,
    ).toBeNull();
  });

  it("throws the server's error, which a 404 or 501 marks as unsupported", async () => {
    mockFetch.mockResolvedValue(jsonResponse({ error: { code: "not_found", message: "no" } }, 404));
    const error = await listInboxPullRequests({ includeArchived: false, after: null }).catch(
      (caught: unknown) => caught,
    );
    expect(error).toBeInstanceOf(ApiError);
    expect(isInboxPullRequestsUnsupported(error)).toBe(true);
    expect(isInboxPullRequestsUnsupported(new ApiError("x", 501, null))).toBe(true);
    expect(isInboxPullRequestsUnsupported(new ApiError("x", 500, null))).toBe(false);
  });
});

describe("retryInboxPullRequests", () => {
  it("retries only server errors and lost connections", () => {
    // Catches a 404 from an older server being asked again.
    expect(retryInboxPullRequests(0, new ApiError("x", 404, null))).toBe(false);
    expect(retryInboxPullRequests(0, new ApiError("x", 429, null))).toBe(false);
    expect(retryInboxPullRequests(0, new ApiError("x", 501, null))).toBe(false);
    expect(retryInboxPullRequests(0, new ApiError("x", 503, null))).toBe(true);
    expect(retryInboxPullRequests(0, new TypeError("Failed to fetch"))).toBe(true);
    expect(retryInboxPullRequests(3, new ApiError("x", 503, null))).toBe(false);
  });
});
