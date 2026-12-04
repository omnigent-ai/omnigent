import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/factoryApi";
import type { Page, TicketSearchResult } from "@/lib/factoryApi";
import { FactoryTicketSearchResults } from "./FactoryTicketSearchResults";

vi.mock("@/lib/factoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  searchTickets: vi.fn(),
}));

const stages = [{ id: "open", name: "Not started" }];

function ticket(id: string, title: string, match: TicketSearchResult["match"]): TicketSearchResult {
  return {
    id,
    title,
    description: "",
    stage_id: "open",
    labels: [],
    latest_update: null,
    requested_by: null,
    comment_count: 0,
    last_position: 0,
    updated_at: 1_700_000_000,
    match,
  };
}

function page(
  data: TicketSearchResult[],
  nextCursor: string | null = null,
): Page<TicketSearchResult> {
  return { data, next_cursor: nextCursor };
}

function view(query: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const element = (nextQuery: string) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <FactoryTicketSearchResults
          projectId="project"
          query={nextQuery}
          stages={stages}
          selectedTicketId={null}
        />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const rendered = render(element(query));
  return {
    ...rendered,
    client,
    rerenderQuery: (nextQuery: string) => rendered.rerender(element(nextQuery)),
  };
}

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

describe("Factory ticket search results", () => {
  it("reports an initial failure without announcing an empty result", async () => {
    vi.mocked(api.searchTickets).mockRejectedValue(new Error("unavailable"));
    view("login");

    expect(await screen.findByText("Search failed.")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Couldn’t search tickets.");
    expect(screen.queryByText("0 matching tickets")).toBeNull();
  });

  it("shows title and description context as highlighted text with ticket navigation", async () => {
    vi.mocked(api.searchTickets).mockResolvedValue(
      page([
        ticket("description", "Investigate timeout", {
          field: "description",
          snippet: "The <script>login</script> redirect fails",
        }),
        ticket("title", "Fix LOGIN redirect", { field: "title", snippet: "" }),
      ]),
    );
    const { container } = view("login");

    const results = await screen.findAllByTestId("factory-ticket-search-result");
    expect(results.map((result) => result.getAttribute("href"))).toEqual([
      "/?ticket=description",
      "/?ticket=title",
    ]);
    expect(screen.getByText(/Description:/).parentElement).toHaveTextContent(
      "Description: The <script>login</script> redirect fails",
    );
    expect(container.querySelector("script")).toBeNull();
    expect([...container.querySelectorAll("mark")].map((mark) => mark.textContent)).toEqual([
      "login",
      "LOGIN",
    ]);
    expect(screen.getAllByText("Not started")).toHaveLength(2);
  });

  it("continues after an empty match page and preserves existing results on a failed continuation", async () => {
    vi.mocked(api.searchTickets)
      .mockResolvedValueOnce(page([], "next"))
      .mockResolvedValueOnce(
        page([ticket("found", "Older login issue", { field: "title", snippet: "" })], "last"),
      )
      .mockRejectedValueOnce(new Error("unavailable"));
    view("login");

    expect(await screen.findByText("No matching tickets yet")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Search more tickets" }));
    expect(await screen.findByRole("link", { name: /Older login issue/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Search more tickets" }));
    expect(await screen.findByText("Couldn’t search more tickets.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Older login issue/ })).toBeInTheDocument();
    expect(api.searchTickets).toHaveBeenNthCalledWith(
      2,
      "project",
      "login",
      "next",
      expect.anything(),
    );
  });

  it("says when the complete search has no matches", async () => {
    vi.mocked(api.searchTickets).mockResolvedValue(page([]));
    view("zebra");

    expect(await screen.findByText("No tickets match “zebra”")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Search more tickets" })).toBeNull();
  });

  it("retries a failed refresh without treating it as pagination", async () => {
    const result = ticket("found", "Login issue", { field: "title", snippet: "" });
    const refreshed = ticket("refreshed", "Refreshed login issue", {
      field: "title",
      snippet: "",
    });
    vi.mocked(api.searchTickets)
      .mockResolvedValueOnce(page([result]))
      .mockRejectedValueOnce(new Error("unavailable"))
      .mockResolvedValueOnce(page([refreshed]));
    const { client } = view("login");
    expect(await screen.findByRole("link", { name: /Login issue/ })).toBeInTheDocument();

    await act(async () => client.invalidateQueries({ queryKey: api.factoryKeys.board("project") }));
    expect(await screen.findByText("Couldn’t refresh search results.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Login issue/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.queryByText("Couldn’t refresh search results.")).toBeNull());
    expect(screen.getByText("1 matching ticket")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Refreshed login issue/ })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /^Login issue/ })).toBeNull();
    expect(api.searchTickets).toHaveBeenCalledTimes(3);
  });

  it("cancels the stale request when the query changes", async () => {
    let oldSignal: AbortSignal | undefined;
    let finishOld!: (value: Page<TicketSearchResult>) => void;
    vi.mocked(api.searchTickets).mockImplementation((_projectId, query, _after, signal) => {
      if (query === "old") {
        oldSignal = signal;
        return new Promise((resolve) => {
          finishOld = resolve;
        });
      }
      return Promise.resolve(
        page([ticket("new", "New result", { field: "description", snippet: "new context" })]),
      );
    });
    const { rerenderQuery } = view("old");
    expect(await screen.findByText("Searching…")).toBeInTheDocument();

    rerenderQuery("new");
    expect(await screen.findByRole("link", { name: /New result/ })).toBeInTheDocument();
    expect(oldSignal?.aborted).toBe(true);
    await act(async () =>
      finishOld(page([ticket("old", "Old result", { field: "title", snippet: "" })])),
    );
    expect(screen.queryByText("Old result")).toBeNull();
  });
});
