import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { factoryKeys } from "@/lib/factoryApi";
import { FactoryTicketPanel } from "./FactoryTicketPanel";
import { FactoryTicketPullRequests } from "./FactoryTicketPullRequests";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const TICKET_ID = "fedcba9876543210fedcba9876543210";
const TICKET = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
const MERGED = "https://github.com/example/repo/pull/7";
const OPEN = "https://github.com/example/repo/pull/8";
const ELSEWHERE = "https://gitlab.example.com/group/repo/-/merge_requests/3";
const NOT_FOUND = { error: { code: "not_found", message: "Not found." } };

type Reply = [status: number, body: unknown];

/** Answers each path with its handler, and every other path with 404. */
function serve(routes: Record<string, () => Reply | Promise<Reply>>): string[] {
  const requested: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      requested.push(path);
      const [status, body] = await (routes[path]?.() ?? [404, NOT_FOUND]);
      return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return requested;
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

const linked = (urls: string[], hasMore = false): Reply => [
  200,
  { object: "list", data: urls.map((url) => ({ url })), has_more: hasMore },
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
  vi.unstubAllGlobals();
});

describe("FactoryTicketPullRequests", () => {
  it("keeps every link while status loads, then shows the state and CI GitHub showed", async () => {
    let answer: (reply: Reply) => void = () => undefined;
    serve({
      [`${TICKET}/pull-requests`]: () => linked([MERGED, OPEN, ELSEWHERE], true),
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
    expect(screen.getByText("Showing the latest 3 pull requests.")).toBeInTheDocument();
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
    const requested = serve({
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
        queryKey: [...factoryKeys.ticket(PROJECT_ID, TICKET_ID), "pull-requests"],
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

  it("keeps plain links when GitHub can't be read", async () => {
    serve({
      [`${TICKET}/pull-requests`]: () => linked([OPEN]),
      [`${TICKET}/pull-requests/status`]: () => [502, { error: { message: "Bad gateway" } }],
    });
    renderSection();
    const [link] = await rows();
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    expect(link).toHaveAttribute("href", OPEN);
    expect(link).toHaveTextContent("Pull request on github.com");
    expect(screen.queryByTestId("pr-status-pills")).not.toBeInTheDocument();
  });

  it.each([
    ["a ticket without pull requests", linked([])],
    ["a server without the listing", [404, NOT_FOUND] as Reply],
  ])("shows nothing and reads no status for %s", async (_, reply) => {
    const requested = serve({ [`${TICKET}/pull-requests`]: () => reply });
    renderSection();
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 20);
      });
    });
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

  it("is part of the ticket panel", async () => {
    serve({
      [TICKET]: () => [
        200,
        {
          id: TICKET_ID,
          title: "Fix the login redirect",
          description: "",
          stage_id: "open",
          labels: [],
          latest_update: null,
          requested_by: null,
          comment_count: 0,
          last_position: 0,
          updated_at: 1_700_000_000,
          ask: null,
        },
      ],
      [`${TICKET}/events`]: () => [200, { object: "list", data: [], next_cursor: null }],
      [`${TICKET}/sessions`]: () => [200, { object: "list", data: [], next_cursor: null }],
      [`${TICKET}/seen`]: () => [200, { ticket_id: TICKET_ID, seen_position: 0 }],
      [`${TICKET}/pull-requests`]: () => linked([MERGED]),
      [`${TICKET}/pull-requests/status`]: () => [
        200,
        { object: "list", data: [prStatus(MERGED, { state: "CLOSED" })] },
      ],
    });
    renderWithClient(
      <FactoryTicketPanel
        projectId={PROJECT_ID}
        ticketId={TICKET_ID}
        stages={[{ id: "open", name: "Open" }]}
        canEdit={false}
        boardHref={`/projects/${PROJECT_ID}`}
        expanded={false}
        onExpandedChange={() => undefined}
        onClose={() => undefined}
      />,
    );
    const panel = await screen.findByTestId("factory-ticket-panel");
    const section = await within(panel).findByRole("region", { name: "Pull requests" });
    expect(await within(section).findByTestId("pr-status-pills")).toHaveTextContent(/^Closed$/);
  });
});
