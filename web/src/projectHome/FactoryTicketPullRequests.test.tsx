import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { factoryKeys } from "@/lib/factoryApi";
import { clearFactoryDraftsForTests } from "./factoryTicketDrafts";
import { FactoryTicketPullRequests, refreshTicketPullRequests } from "./FactoryTicketPullRequests";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const TICKET_ID = "fedcba9876543210fedcba9876543210";
const TICKET = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
const MERGED = "https://github.com/example/repo/pull/7";
const OPEN = "https://github.com/example/repo/pull/8";
const ELSEWHERE = "https://gitlab.example.com/group/repo/-/merge_requests/3";
const NOT_FOUND = { error: { code: "not_found", message: "Not found." } };

type Reply = [status: number, body: unknown];

/**
 * Answers each path with its handler, and every other path with 404. Records each
 * request (path and query) when it's sent and again once it's answered.
 */
function serve(routes: Record<string, (url: URL) => Reply | Promise<Reply>>) {
  const requested: string[] = [];
  const answered: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input), "http://localhost");
      const sent = `${url.pathname}${url.search}`;
      requested.push(sent);
      const [status, body] = await (routes[url.pathname]?.(url) ?? [404, NOT_FOUND]);
      answered.push(sent);
      return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return { requested, answered };
}

/** Waits until *path* was answered and React has rendered what that answer changes. */
async function settled(answered: string[], path: string) {
  await waitFor(() => expect(answered).toContain(path));
  await act(async () => {});
}

function renderWithClient(node: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

function renderSection() {
  return renderWithClient(
    <FactoryTicketPullRequests projectId={PROJECT_ID} ticketId={TICKET_ID} />,
  );
}

const linked = (urls: string[], nextCursor: string | null = null): Reply => [
  200,
  { object: "list", data: urls.map((url) => ({ url })), next_cursor: nextCursor },
];

function prStatus(url: string, overrides: Record<string, unknown> = {}) {
  return {
    url,
    state: "OPEN",
    is_draft: false,
    merge_state_status: null,
    checks_supported: true,
    checks: { failing: 0, pending: 0, total: 0, partial: false },
    ...overrides,
  };
}

async function rows() {
  const section = await screen.findByRole("region", { name: "Pull requests" });
  return within(section).getAllByRole("link");
}

afterEach(() => {
  cleanup();
  clearFactoryDraftsForTests();
  vi.unstubAllGlobals();
});

describe("FactoryTicketPullRequests", () => {
  it("offers Attach PR in an empty section, and Cancel clears its URL and returns focus", async () => {
    serve({ [`${TICKET}/pull-requests`]: () => linked([]) });
    const submit = vi.fn().mockResolvedValue(true);
    renderWithClient(
      <FactoryTicketPullRequests
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        attachment={{ pending: false, submit }}
      />,
    );
    const section = await screen.findByRole("region", { name: "Pull requests" });
    expect(section).toHaveTextContent("No pull requests attached.");
    const button = within(section).getByRole("button", { name: "Attach PR" });
    fireEvent.click(button);
    const input = within(section).getByRole("textbox");
    await waitFor(() => expect(input).toHaveFocus());
    fireEvent.change(input, { target: { value: "not posted" } });
    fireEvent.click(within(section).getByRole("button", { name: "Cancel" }));
    expect(within(section).queryByRole("form")).not.toBeInTheDocument();
    expect(button).toHaveFocus();
    expect(submit).not.toHaveBeenCalled();
    fireEvent.click(button);
    expect(within(section).getByRole("textbox")).toHaveValue("");
    fireEvent.click(within(section).getByRole("button", { name: "Cancel" }));
  });

  it("keeps every link while status loads, then shows the state and CI GitHub showed", async () => {
    let answer: (reply: Reply) => void = () => undefined;
    serve({
      [`${TICKET}/pull-requests`]: () => linked([MERGED, OPEN, ELSEWHERE]),
      [`${TICKET}/pull-requests/status`]: () =>
        new Promise<Reply>((resolve) => {
          answer = resolve;
        }),
    });
    renderSection();

    const [merged, open, elsewhere] = await rows();
    expect(merged).toHaveAttribute("href", MERGED);
    expect(merged).toHaveTextContent("example/repo #7");
    expect(merged).toHaveTextContent("Pull request on github.com");
    expect(open).toHaveTextContent("example/repo #8");
    expect(elsewhere).toHaveTextContent("group/repo #3");
    // Nothing claims a state before GitHub answers.
    expect(screen.queryByTestId("pr-status-pills")).not.toBeInTheDocument();

    await act(async () => {
      answer([
        200,
        {
          object: "list",
          data: [
            prStatus(MERGED, { state: "MERGED", is_draft: true }),
            prStatus(OPEN, {
              merge_state_status: "DIRTY",
              checks: { failing: 2, pending: 1, total: 4, partial: false },
            }),
          ],
        },
      ]);
    });
    const [shownMerged, shownOpen, shownElsewhere] = await rows();
    expect(await within(shownMerged).findByTestId("pr-status-pills")).toHaveTextContent(/^Merged$/);
    expect(within(shownOpen).getByTestId("pr-status-pills")).toHaveTextContent(
      "OpenMerge conflicts2 checks failing",
    );
    expect(shownOpen).toHaveAttribute("href", OPEN);
    // GitHub shows no status for another code host's link, which stays plain.
    expect(shownElsewhere).toHaveTextContent("Pull request on gitlab.example.com");
    expect(within(shownElsewhere).queryByTestId("pr-status-pills")).not.toBeInTheDocument();
  });

  it("reads status again for a newly linked pull request, keeping the shown ones", async () => {
    let urls = [OPEN];
    let answer: (reply: Reply) => void = () => undefined;
    let reads = 0;
    const { requested } = serve({
      [`${TICKET}/pull-requests`]: () => linked(urls),
      [`${TICKET}/pull-requests/status`]: () => {
        reads += 1;
        if (reads === 1) return [200, { object: "list", data: [prStatus(OPEN)] }];
        return new Promise<Reply>((resolve) => {
          answer = resolve;
        });
      },
    });
    const client = renderSection();
    const [open] = await rows();
    expect(await within(open).findByTestId("pr-status-pills")).toHaveTextContent(/^Open$/);

    // Only the listing refreshes, as after a write; the status follows its new links.
    urls = [OPEN, MERGED];
    act(() => {
      void client.invalidateQueries({
        queryKey: factoryKeys.ticketPullRequests(PROJECT_ID, TICKET_ID),
        exact: true,
      });
    });
    await waitFor(() => expect(reads).toBe(2));
    const [stillOpen, added] = await rows();
    expect(within(stillOpen).getByTestId("pr-status-pills")).toHaveTextContent(/^Open$/);
    expect(added).toHaveTextContent("Pull request on github.com");
    await act(async () => {
      answer([
        200,
        { object: "list", data: [prStatus(OPEN), prStatus(MERGED, { state: "MERGED" })] },
      ]);
    });
    const [, merged] = await rows();
    expect(await within(merged).findByTestId("pr-status-pills")).toHaveTextContent(/^Merged$/);
    expect(requested.filter((path) => path.endsWith("/status"))).toHaveLength(2);
  });

  it("refreshes each loaded page's statuses once, after its listing, even when links change", async () => {
    let newest = [OPEN];
    let merged = false;
    let deferListing = false;
    let finishListing!: (reply: Reply) => void;
    const listing = `${TICKET}/pull-requests`;
    const status = `${listing}/status`;
    const { requested, answered } = serve({
      [listing]: (url) => {
        if (url.searchParams.get("after") !== "41") return linked(newest, "41");
        if (!deferListing) return linked([MERGED]);
        return new Promise<Reply>((resolve) => {
          finishListing = resolve;
        });
      },
      [status]: (url) => [
        200,
        {
          object: "list",
          data: (url.searchParams.get("after") === "41" ? [MERGED] : newest).map((linkUrl) =>
            prStatus(linkUrl, merged ? { state: "MERGED" } : {}),
          ),
        },
      ],
    });
    const client = renderSection();
    const [open] = await rows();
    expect(await within(open).findByTestId("pr-status-pills")).toHaveTextContent(/^Open$/);
    fireEvent.click(screen.getByRole("button", { name: "Show older pull requests" }));
    await waitFor(async () => expect(await rows()).toHaveLength(2));
    expect(await within((await rows())[1]).findByTestId("pr-status-pills")).toHaveTextContent(
      /^Open$/,
    );
    requested.length = 0;
    answered.length = 0;

    const refresh = async () => {
      deferListing = true;
      let refreshed!: Promise<void>;
      act(() => {
        refreshed = refreshTicketPullRequests(client, PROJECT_ID, TICKET_ID);
      });
      await waitFor(() => expect(requested).toContain(`${listing}?after=41`));
      await act(async () => {});
      expect(answered).toContain(listing);
      expect(answered).not.toContain(`${listing}?after=41`);
      expect(requested.filter((path) => path.startsWith(status))).toEqual([]);
      await act(async () => {
        finishListing(linked([MERGED]));
        await refreshed;
      });
      await waitFor(() =>
        expect(answered.filter((path) => path.startsWith(status))).toHaveLength(2),
      );
      await act(async () => {});
      expect(requested.filter((path) => path.startsWith(status)).sort()).toEqual([
        status,
        `${status}?after=41`,
      ]);
      for (const query of ["", "?after=41"]) {
        expect(requested.indexOf(`${listing}${query}`)).toBeGreaterThanOrEqual(0);
        expect(requested.indexOf(`${listing}${query}`)).toBeLessThan(
          requested.indexOf(`${status}${query}`),
        );
      }
    };

    // Unchanged links still need the latest state from both pages.
    merged = true;
    await refresh();
    await waitFor(async () => {
      for (const link of await rows())
        expect(within(link).getByTestId("pr-status-pills")).toHaveTextContent(/^Merged$/);
    });
    requested.length = 0;
    answered.length = 0;
    // A changed first page reads under its new links, without refetching its old status key.
    newest = [OPEN, "https://github.com/example/repo/pull/9"];
    await refresh();
    expect(await rows()).toHaveLength(3);
    await waitFor(async () => {
      for (const link of await rows())
        expect(within(link).getByTestId("pr-status-pills")).toHaveTextContent(/^Merged$/);
    });
  });

  it("keeps the shown links when a refresh of the listing fails", async () => {
    let fail = false;
    serve({
      [`${TICKET}/pull-requests`]: () =>
        fail ? [500, { error: { message: "Database busy" } }] : linked([OPEN]),
      [`${TICKET}/pull-requests/status`]: () => [200, { object: "list", data: [] }],
    });
    const client = renderWithClient(
      <FactoryTicketPullRequests
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        attachment={{ pending: false, submit: vi.fn() }}
      />,
    );
    const [link] = await rows();
    expect(link).toHaveAttribute("href", OPEN);
    const section = screen.getByRole("region", { name: "Pull requests" });
    fireEvent.click(within(section).getByRole("button", { name: "Attach PR" }));
    fireEvent.change(within(section).getByRole("textbox"), { target: { value: "kept draft" } });
    fail = true;
    await act(async () => {
      await client.refetchQueries({
        queryKey: factoryKeys.ticketPullRequests(PROJECT_ID, TICKET_ID),
        exact: true,
      });
    });
    const [still] = await rows();
    expect(still).toHaveAttribute("href", OPEN);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(within(section).getByRole("textbox")).toHaveValue("kept draft");
    fireEvent.click(within(section).getByRole("button", { name: "Cancel" }));
  });

  it("pages older pull requests with their own statuses, retrying a failed page and showing a repeated link once", async () => {
    let olderFails = true;
    const { requested } = serve({
      [`${TICKET}/pull-requests`]: (url) => {
        if (url.searchParams.get("after") !== "41") return linked([OPEN], "41");
        return olderFails ? [500, { error: { message: "Database busy" } }] : linked([OPEN, MERGED]);
      },
      [`${TICKET}/pull-requests/status`]: (url) => [
        200,
        {
          object: "list",
          data:
            url.searchParams.get("after") === "41"
              ? [prStatus(OPEN), prStatus(MERGED, { state: "MERGED" })]
              : [prStatus(OPEN)],
        },
      ],
    });
    renderSection();
    expect(await rows()).toHaveLength(1);
    fireEvent.click(await screen.findByRole("button", { name: "Show older pull requests" }));
    // A failed older page keeps the newer links and offers its own retry.
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t load older pull requests.");
    const [kept] = await rows();
    expect(kept).toHaveAttribute("href", OPEN);
    expect(screen.queryByRole("button", { name: "Show older pull requests" })).toBeNull();
    olderFails = false;
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(async () => expect(await rows()).toHaveLength(2));
    const [open, merged] = await rows();
    expect(open).toHaveAttribute("href", OPEN);
    expect(await within(merged).findByTestId("pr-status-pills")).toHaveTextContent(/^Merged$/);
    expect(requested).toContain(`${TICKET}/pull-requests/status?after=41`);
    expect(screen.queryByRole("button", { name: "Show older pull requests" })).toBeNull();
  });

  it("keeps plain links when GitHub can't be read", async () => {
    const { requested, answered } = serve({
      [`${TICKET}/pull-requests`]: () => linked([OPEN]),
      [`${TICKET}/pull-requests/status`]: () => [502, { error: { message: "Bad gateway" } }],
    });
    renderSection();
    const [link] = await rows();
    await settled(answered, `${TICKET}/pull-requests/status`);
    expect(requested).toContain(`${TICKET}/pull-requests/status`);
    expect(link).toHaveAttribute("href", OPEN);
    expect(link).toHaveTextContent("Pull request on github.com");
    expect(screen.queryByTestId("pr-status-pills")).not.toBeInTheDocument();
  });

  it.each([
    ["a ticket without pull requests", linked([]), false],
    ["a server without the listing", [404, NOT_FOUND] as Reply, false],
    ["an attachment-enabled server without the listing", [404, NOT_FOUND] as Reply, true],
  ])("shows nothing and reads no status for %s", async (_, reply, canAttach) => {
    const { requested, answered } = serve({ [`${TICKET}/pull-requests`]: () => reply });
    renderWithClient(
      <FactoryTicketPullRequests
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        attachment={canAttach ? { pending: false, submit: vi.fn() } : undefined}
      />,
    );
    await settled(answered, `${TICKET}/pull-requests`);
    expect(screen.queryByRole("region", { name: "Pull requests" })).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(requested).toEqual([`${TICKET}/pull-requests`]);
  });

  it("offers a retry when the listing fails", async () => {
    let fail = true;
    serve({
      [`${TICKET}/pull-requests`]: () =>
        fail ? [500, { error: { message: "Database busy" } }] : linked([OPEN]),
    });
    renderSection();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t load pull requests.");
    fail = false;
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    const [link] = await rows();
    expect(link).toHaveAttribute("href", OPEN);
  });
});
