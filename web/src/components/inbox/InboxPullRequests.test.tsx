// The Inbox Pull requests tab: loading and paging, "not available" servers, filters, grouping,
// sorting, session links, https-only PR links and the refresh recheck.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/apiError";
import * as api from "@/lib/inboxPullRequestsApi";
import type {
  InboxPullRequest,
  InboxPullRequestList,
  InboxPullRequestSession,
} from "@/lib/inboxPullRequestsApi";
import {
  INBOX_PULL_REQUESTS_AUTO_LOAD_PAGES,
  INBOX_PULL_REQUESTS_REFRESH_RECHECK_MS,
} from "@/hooks/useInboxPullRequests";

import { InboxPullRequests } from "./InboxPullRequests";

vi.mock("@/lib/inboxPullRequestsApi", async (importActual) => ({
  ...(await importActual<typeof api>()),
  listInboxPullRequests: vi.fn(),
}));

const list = vi.mocked(api.listInboxPullRequests);

function session(overrides: Partial<InboxPullRequestSession> = {}): InboxPullRequestSession {
  return {
    id: "conv_a",
    title: "Widget work",
    status: "idle",
    updated_at: Math.floor(Date.now() / 1000) - 3 * 3600,
    archived: false,
    run_interrupted_at: null,
    relationship: "created",
    runner_online: true,
    host_online: true,
    ...overrides,
  };
}

function pr(number: number, overrides: Partial<InboxPullRequest> = {}): InboxPullRequest {
  return {
    url: `https://git.example.com/acme/widgets/pull/${number}`,
    provider: "github",
    host: "git.example.com",
    repository: "acme/widgets",
    number,
    title: `PR ${number}`,
    state: "OPEN",
    is_draft: false,
    state_checked_at: null,
    last_seen_at: 1_800_000_000,
    sessions: [session()],
    ...overrides,
  };
}

function page(data: InboxPullRequest[], overrides: Partial<InboxPullRequestList> = {}) {
  return { data, next_cursor: null, refresh_pending: false, ...overrides };
}

/** Answers each `after` cursor ("" for the first page) a moment later, as a server would. */
function serve(byCursor: Record<string, InboxPullRequestList | Error>) {
  list.mockImplementation(async ({ after }) => {
    await new Promise((resolve) => {
      setTimeout(resolve, 5);
    });
    const answer = byCursor[after ?? ""];
    if (answer === undefined) throw new Error(`No page for cursor ${after}`);
    if (answer instanceof Error) throw answer;
    return answer;
  });
}

const FIRST = { includeArchived: false, after: null };
const settle = () =>
  act(async () => {
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
  });

/** A response that lands only when the test says so, as a slow server's would. */
function slowResponse(value: InboxPullRequestList) {
  let land = () => {};
  const promise = new Promise<InboxPullRequestList>((resolve) => {
    land = () => resolve(value);
  });
  return { promise, land };
}

function renderTab() {
  // The hook's own retry rule, without waiting between attempts, so a retried 404 would show.
  const client = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
  const result = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <InboxPullRequests />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...result, client };
}

function choose(menuTestId: string, choice: string) {
  fireEvent.pointerDown(screen.getByTestId(menuTestId), { button: 0, ctrlKey: false });
  fireEvent.click(screen.getByRole("menuitemradio", { name: choice }));
}

const rowTitles = () =>
  screen
    .queryAllByTestId("inbox-pull-request")
    .map((row) => within(row).getByTestId("inbox-pull-request-title").textContent);

beforeEach(() => {
  list.mockResolvedValue(page([]));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
  localStorage.clear();
});

describe("InboxPullRequests", () => {
  it("shows the rows once a slow response lands", async () => {
    // Catches a tab that renders its empty state before the list has arrived.
    const response = slowResponse(page([pr(12)]));
    list.mockReturnValue(response.promise);
    renderTab();
    expect(await screen.findByText("Loading pull requests…")).toBeInTheDocument();
    expect(screen.queryByText("No pull requests here")).toBeNull();

    await act(async () => response.land());
    expect(await screen.findByText("PR 12")).toBeInTheDocument();
    expect(screen.getByText("acme/widgets#12")).toBeInTheDocument();
    expect(list).toHaveBeenCalledWith(FIRST, expect.anything());
  });

  it("says the list isn't available on a server that answers 404, without retrying", async () => {
    // Catches an old server (or the flag off) crashing the tab or being asked again and again.
    list.mockRejectedValue(new ApiError("Not found", 404, null));
    renderTab();
    expect(await screen.findByTestId("inbox-pull-requests-unavailable")).toHaveTextContent(
      "Pull requests aren’t available on this server yet.",
    );
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(list).toHaveBeenCalledTimes(1);
  });

  it("filters by state and session, ignoring a stored session that no longer links a PR", async () => {
    // Catches a menu that doesn't filter or persist, or a stale stored session id leaving
    // the tab empty. Which states count as Open is the model's test.
    localStorage.setItem("omnigent:inbox-pull-requests-session", "conv_gone");
    list.mockResolvedValue(
      page([
        pr(1, { title: "From A" }),
        pr(2, { title: "From B", sessions: [session({ id: "conv_b", title: "Gadget work" })] }),
        pr(3, { title: "Merged B", state: "MERGED", sessions: [session({ id: "conv_b" })] }),
      ]),
    );
    renderTab();
    await screen.findByText("From A");
    expect(rowTitles()).toHaveLength(2);
    expect(localStorage.getItem("omnigent:inbox-pull-requests-session")).toBe("conv_gone");

    choose("inbox-pull-requests-session", "Gadget work");
    expect(rowTitles()).toEqual(["From B"]);
    expect(localStorage.getItem("omnigent:inbox-pull-requests-session")).toBe("conv_b");
    choose("inbox-pull-requests-state", "Merged");
    expect(rowTitles()).toEqual(["Merged B"]);
    expect(localStorage.getItem("omnigent:inbox-pull-requests-state")).toBe("merged");
  });

  it("asks for archived sessions only once the toggle is on, and remembers it", async () => {
    // Catches the toggle changing the view without asking the server for archived sessions.
    renderTab();
    await waitFor(() => expect(list).toHaveBeenCalledWith(FIRST, expect.anything()));
    fireEvent.click(screen.getByRole("checkbox", { name: "Include archived sessions" }));
    await waitFor(() =>
      expect(list).toHaveBeenCalledWith({ includeArchived: true, after: null }, expect.anything()),
    );
    expect(localStorage.getItem("omnigent:inbox-pull-requests-include-archived")).toBe("true");
  });

  it("marks a stopped agent and an idle session, and offers no chip on a merged PR", async () => {
    // Catches idle sessions reading as stopped, or merged PRs asking for follow-up.
    list.mockResolvedValue(
      page([
        pr(1, {
          title: "Stalled",
          sessions: [session({ id: "conv_s", title: "Stopped one", status: "failed" })],
        }),
        pr(2, { title: "Waiting" }),
        pr(3, { title: "Done", state: "MERGED" }),
      ]),
    );
    localStorage.setItem("omnigent:inbox-pull-requests-state", "all");
    renderTab();
    const stopped = await screen.findByRole("region", { name: "Agent stopped" });
    const stoppedRow = within(stopped).getByTestId("inbox-pull-request");
    expect(within(stoppedRow).getByText("Agent stopped")).toBeInTheDocument();
    expect(within(stopped).getByText("Stalled")).toBeInTheDocument();
    const open = screen.getByRole("region", { name: "Other open" });
    expect(within(open).getByText("Idle 3h")).toBeInTheDocument();
    const merged = screen.getByRole("region", { name: "Merged" });
    expect(within(merged).queryByText(/^Idle|Agent stopped/)).toBeNull();
  });

  it("links each session of a PR that two sessions share", async () => {
    // Catches only the first session (the session list's one PR) being reachable.
    list.mockResolvedValue(
      page([
        pr(7, {
          sessions: [
            session({ id: "conv/a", title: "First" }),
            session({ id: "conv_b", title: null }),
          ],
        }),
      ]),
    );
    renderTab();
    expect(await screen.findByRole("link", { name: "First" })).toHaveAttribute(
      "href",
      "/c/conv%2Fa",
    );
    expect(screen.getByRole("link", { name: "New session" })).toHaveAttribute("href", "/c/conv_b");
  });

  it("groups by session and orders by title when chosen, and persists both", async () => {
    // Catches a PR shared by two sessions showing up under only one of them, or the
    // session filter not reaching the grouping.
    const work = session({ id: "conv_a", title: "A work" });
    list.mockResolvedValue(
      page([
        pr(1, { title: "Beta", sessions: [work] }),
        pr(2, { title: "Alpha", sessions: [work, session({ id: "conv_b", title: "B work" })] }),
      ]),
    );
    renderTab();
    await screen.findByText("Beta");
    choose("inbox-pull-requests-grouping", "Session");
    choose("inbox-pull-requests-order", "Title");
    const titles = (name: string) =>
      within(screen.getByRole("region", { name }))
        .getAllByTestId("inbox-pull-request")
        .map((row) => within(row).getByTestId("inbox-pull-request-title").textContent);
    expect(titles("A work")).toEqual(["Alpha", "Beta"]);
    expect(titles("B work")).toEqual(["Alpha"]);
    expect(localStorage.getItem("omnigent:inbox-pull-requests-grouping")).toBe("session");
    expect(localStorage.getItem("omnigent:inbox-pull-requests-order")).toBe("title");
    // Title's natural direction is A to Z, the default direction's opposite.
    expect(localStorage.getItem("omnigent:inbox-pull-requests-direction")).toBe("ascending");

    choose("inbox-pull-requests-session", "B work");
    expect(titles("B work")).toEqual(["Alpha"]);
    expect(screen.queryByRole("region", { name: "A work" })).toBeNull();
  });

  it("loads pages on its own up to the cap, then loads the next on Load more", async () => {
    // Catches paging that stops after one page, never stops, loses Load more, or lists a
    // PR found on two pages twice.
    const cap = INBOX_PULL_REQUESTS_AUTO_LOAD_PAGES;
    const byCursor: Record<string, InboxPullRequestList> = {};
    for (let n = 1; n <= cap + 2; n += 1) {
      byCursor[n === 1 ? "" : `c${n - 1}`] = page([pr(n)], { next_cursor: `c${n}` });
    }
    // How pages merge is the model's test; this checks the list uses the merge.
    byCursor.c1.data.push(pr(1, { sessions: [session({ id: "conv_b" })] }));
    serve(byCursor);
    renderTab();
    expect(await screen.findByRole("button", { name: "Load more" })).toBeInTheDocument();
    expect(rowTitles().filter((title) => title === "PR 1")).toHaveLength(1);
    expect(list).toHaveBeenCalledTimes(cap);
    expect(list).toHaveBeenLastCalledWith(
      { includeArchived: false, after: `c${cap - 1}` },
      expect.anything(),
    );
    expect(screen.getByText(`PR ${cap}`)).toBeInTheDocument();
    expect(screen.getByText("More sessions aren’t loaded yet.")).toBeInTheDocument();
    await settle();
    expect(list).toHaveBeenCalledTimes(cap);

    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText(`PR ${cap + 1}`)).toBeInTheDocument();
    expect(list).toHaveBeenCalledTimes(cap + 1);
    expect(await screen.findByRole("button", { name: "Load more" })).toBeInTheDocument();
    await settle();
    expect(list).toHaveBeenCalledTimes(cap + 1);
  });

  it("reads past an empty page that has a cursor, and offers no Load more at the end", async () => {
    // Catches an empty page with more sessions behind it read as "no pull requests".
    serve({
      "": page([], { next_cursor: "c1" }),
      c1: page([pr(2)]),
    });
    renderTab();
    expect(await screen.findByText("PR 2")).toBeInTheDocument();
    expect(list).toHaveBeenCalledTimes(2);
    await settle();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    expect(screen.queryByText("More sessions aren’t loaded yet.")).toBeNull();
  });

  it("says nothing matched only once the pages it loads on its own are in", async () => {
    // Catches "No pull requests here" shown beside the spinner for the next page.
    serve({
      "": page([], { next_cursor: "c1" }),
      c1: page([], { next_cursor: "c2" }),
      c2: page([]),
    });
    renderTab();
    await screen.findByText("Loading more sessions…");
    expect(screen.queryByText("No pull requests here")).toBeNull();
    expect(await screen.findByText("No pull requests here")).toBeInTheDocument();
    expect(list).toHaveBeenCalledTimes(3);
    expect(screen.queryByText("Loading more sessions…")).toBeNull();
  });

  it("says none are in the loaded sessions, not none at all, while more can be loaded", async () => {
    // Catches the final "No pull requests here" shown above Load more.
    const byCursor: Record<string, InboxPullRequestList> = {};
    for (let n = 1; n <= INBOX_PULL_REQUESTS_AUTO_LOAD_PAGES; n += 1) {
      byCursor[n === 1 ? "" : `c${n - 1}`] = page([], { next_cursor: `c${n}` });
    }
    serve(byCursor);
    renderTab();
    expect(await screen.findByRole("button", { name: "Load more" })).toBeInTheDocument();
    expect(screen.getByText("No pull requests in the sessions loaded so far")).toBeInTheDocument();
    expect(screen.queryByText("No pull requests here")).toBeNull();
    expect(screen.queryByText(/will show up here/)).toBeNull();
  });

  it("offers no Load more when the first page is the last", async () => {
    // Catches a null cursor read as more to load.
    serve({ "": page([pr(1)]) });
    renderTab();
    expect(await screen.findByText("PR 1")).toBeInTheDocument();
    await settle();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    expect(screen.queryByText("Loading more sessions…")).toBeNull();
    expect(list).toHaveBeenCalledTimes(1);
  });

  it("starts paging again from the first page when archived sessions are included", async () => {
    // Catches the toggle continuing from the other list's cursor.
    serve({ "": page([pr(1)], { next_cursor: "c1" }), c1: page([pr(2)]) });
    renderTab();
    expect(await screen.findByText("PR 2")).toBeInTheDocument();
    expect(list).toHaveBeenCalledTimes(2);

    serve({ "": page([pr(3)], { next_cursor: "a1" }), a1: page([pr(4)]) });
    fireEvent.click(screen.getByRole("checkbox", { name: "Include archived sessions" }));
    expect(await screen.findByText("PR 4")).toBeInTheDocument();
    expect(list.mock.calls.slice(2).map(([request]) => request)).toEqual([
      { includeArchived: true, after: null },
      { includeArchived: true, after: "a1" },
    ]);
    expect(screen.queryByText("PR 1")).toBeNull();
  });

  it("stops loading on its own when a page fails, and Load more tries it again", async () => {
    // Catches a failing page being asked for in a loop, or hiding the rows already loaded.
    serve({
      "": page([pr(1)], { next_cursor: "c1" }),
      c1: new ApiError("Bad cursor", 400, null),
    });
    renderTab();
    expect(await screen.findByText("Couldn’t load more sessions.")).toBeInTheDocument();
    expect(screen.getByText("PR 1")).toBeInTheDocument();
    await settle();
    expect(list).toHaveBeenCalledTimes(2);

    serve({ "": page([pr(1)], { next_cursor: "c1" }), c1: page([pr(2)]) });
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("PR 2")).toBeInTheDocument();
    expect(screen.queryByText("Couldn’t load more sessions.")).toBeNull();
  });

  it("opens only https links on the code host", async () => {
    // Catches a non-https link reaching an href.
    list.mockResolvedValue(
      page([
        pr(1, { title: "Safe" }),
        pr(2, { title: "Plain", url: "http://git.example.com/acme/widgets/pull/2" }),
        pr(3, { title: "Script", url: "javascript:alert(1)" }),
      ]),
    );
    renderTab();
    await screen.findByText("Script");
    const links = screen.getAllByRole("link", { name: /Open on/ });
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute("href", "https://git.example.com/acme/widgets/pull/1");
    expect(links[0]).toHaveAccessibleName("Open on git.example.com");
  });

  it("reads the loaded pages once more after a refresh was requested, and only once", async () => {
    // Catches a pending refresh never landing, turning the tab into a poll, or the
    // re-read paging on past what was loaded.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    serve({
      "": page([pr(1)], { next_cursor: "c1", refresh_pending: true }),
      c1: page([pr(2)]),
    });
    renderTab();
    await screen.findByText("PR 2");
    expect(list).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(INBOX_PULL_REQUESTS_REFRESH_RECHECK_MS);
    });
    await waitFor(() => expect(list).toHaveBeenCalledTimes(4));
    expect(list.mock.calls.slice(2).map(([request]) => request.after)).toEqual([null, "c1"]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(INBOX_PULL_REQUESTS_REFRESH_RECHECK_MS * 3);
    });
    expect(list).toHaveBeenCalledTimes(4);
  });

  it("skips the refresh recheck once Load more has gone past the cap", async () => {
    // Catches a recheck re-reading every page the viewer loaded by hand.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const cap = INBOX_PULL_REQUESTS_AUTO_LOAD_PAGES;
    const byCursor: Record<string, InboxPullRequestList> = {};
    for (let n = 1; n <= cap + 3; n += 1) {
      byCursor[n === 1 ? "" : `c${n - 1}`] = page([pr(n)], {
        next_cursor: `c${n}`,
        refresh_pending: n === 1,
      });
    }
    serve(byCursor);
    renderTab();
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText(`PR ${cap + 1}`);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText(`PR ${cap + 2}`);
    fireEvent.click(await screen.findByRole("button", { name: "Load more" }));
    await screen.findByText(`PR ${cap + 3}`);
    await screen.findByRole("button", { name: "Load more" });
    expect(list).toHaveBeenCalledTimes(cap + 3);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(INBOX_PULL_REQUESTS_REFRESH_RECHECK_MS * 2);
    });
    expect(list).toHaveBeenCalledTimes(cap + 3);
  });
});
