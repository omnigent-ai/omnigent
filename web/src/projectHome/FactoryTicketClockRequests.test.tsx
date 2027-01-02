// Selective clock rendering must preserve the board’s existing requests.
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { Profiler } from "react";
import { MemoryRouter } from "react-router-dom";
import { factoryKeys, type Ticket, type TicketCardStatus } from "@/lib/factoryApi";
import { TicketCards, TicketCardRelationsProvider } from "./FactoryTicketCards";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import {
  CardStatusProvider,
  TicketCardStall,
  TicketCardStatusLine,
  TicketCardActivity,
  TicketCardAgents,
  useCardLinkMetadata,
} from "./FactoryTicketCardStatus";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each(["status consumer", "memoized card"])(
  "guards identities request timing at the hidden stall threshold through a %s",
  async (path) => {
    vi.useFakeTimers();
    const started = Date.now();
    const requests: { at: number; url: string }[] = [];
    const identities = {
      data: [{ id: "lead", name: "Lead", active_session_id: null }],
      router_identity_id: null,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        requests.push({ at: Date.now() - started, url: String(input) });
        return Response.json(identities);
      }),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { ...APP_QUERY_DEFAULTS, retry: false } },
    });
    client.setQueryData(factoryKeys.identities("project"), identities, {
      updatedAt: started - 31_000,
    });
    const status: TicketCardStatus = {
      observed_at: started / 1000,
      receivedAt: started,
      wait: null,
      agents: [],
      agents_total: 0,
      agents_total_capped: false,
      stall: { idle_since: started / 1000 - 1799, after_s: 1800 },
    };
    render(
      <QueryClientProvider client={client}>
        <CardStatusProvider projectId="project" enabled visible>
          <MemoryRouter>
            <div hidden>
              {path === "status consumer" ? (
                <TicketCardStall ticketId="synthetic" status={status} />
              ) : (
                <TicketCards
                  tickets={[
                    {
                      id: "synthetic",
                      title: "Synthetic ticket",
                      description: "",
                      stage_id: "open",
                      latest_update: null,
                      requested_by: "owner@example.com",
                      last_position: 0,
                      labels: [],
                      related_ids: [],
                      comment_count: 0,
                      updated_at: started / 1000,
                      card_status: status,
                    },
                  ]}
                  unread={[]}
                  selectedTicketId={null}
                  emptyLabel="Empty"
                />
              )}
            </div>
          </MemoryRouter>
        </CardStatusProvider>
      </QueryClientProvider>,
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(999);
    });
    expect(screen.queryByTestId("factory-card-stall")).not.toBeInTheDocument();
    expect(requests).toEqual([]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    expect(screen.getByTestId("factory-card-stall")).toHaveTextContent("Stalled");
    expect(requests).toEqual([
      { at: 1000, url: "/v1/projects/project/identities?limit=100&include_sessions=true" },
    ]);
    client.clear();
  },
);

it("renders clock consumers only when their text or mount state changes", async () => {
  vi.useFakeTimers();
  const started = Date.now();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => Response.json({ data: [], router_identity_id: null })),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // A fresh cache separates the stall's minute tick from identities query notifications.
  client.setQueryDefaults(factoryKeys.identities("project"), { staleTime: Infinity });
  client.setQueryData(factoryKeys.identities("project"), { data: [], router_identity_id: null });
  const status: TicketCardStatus = {
    observed_at: started / 1000,
    receivedAt: started,
    wait: null,
    agents: [],
    agents_total: 0,
    agents_total_capped: false,
    stall: null,
  };
  const timed = {
    ...status,
    wait: {
      kind: "until" as const,
      reason: null,
      responders: [],
      raised_at: null,
      until: started / 1000 + 2,
    },
  };
  const running = {
    ...status,
    agents: [
      {
        session_id: "worker",
        name: "Worker",
        state: "running" as const,
        last_update: null,
        raised_ask: false,
        can_respond: false,
      },
    ],
    agents_total: 1,
  };
  client.setQueryData(["session", "worker"], {
    id: "worker",
    agent_name: "claude",
    harness: "claude-sdk",
  });
  const commits: Record<string, number> = {};
  const record = (id: string) => {
    commits[id] = (commits[id] ?? 0) + 1;
  };
  function Metadata() {
    const { title } = useCardLinkMetadata(null, timed, true);
    return <output>{title}</output>;
  }
  render(
    <QueryClientProvider client={client}>
      <CardStatusProvider projectId="project" enabled visible>
        <Profiler id="static" onRender={record}>
          <TicketCardStatusLine status={{ ...status, wait: { ...timed.wait, kind: "unknown" } }} />
        </Profiler>
        <Profiler id="timed" onRender={record}>
          <TicketCardStatusLine status={timed} />
        </Profiler>
        <Profiler id="link" onRender={record}>
          <Metadata />
        </Profiler>
        <Profiler id="stall" onRender={record}>
          <TicketCardStall
            ticketId="one"
            status={{ ...status, stall: { idle_since: started / 1000 - 119, after_s: 60 } }}
          />
        </Profiler>
        <Profiler id="agents" onRender={record}>
          <a href="#worker" aria-describedby="agents-description">
            Worker ticket
          </a>
          <div id="agents-description" data-testid="agents-description">
            <TicketCardAgents status={running} />
          </div>
        </Profiler>
        <Profiler id="activity" onRender={record}>
          <TicketCardActivity
            status={{
              ...status,
              agents: [
                {
                  session_id: "worker",
                  name: "Worker",
                  state: "running",
                  last_update: null,
                  raised_ask: false,
                  can_respond: false,
                },
              ],
              agents_total: 1,
            }}
          />
        </Profiler>
      </CardStatusProvider>
    </QueryClientProvider>,
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  expect(fetch).not.toHaveBeenCalled();
  const initial = { ...commits };
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  expect(commits).toEqual({ ...initial, stall: initial.stall + 1 });
  expect(fetch).not.toHaveBeenCalled();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  expect(commits).toEqual({
    ...initial,
    stall: initial.stall + 1,
    timed: initial.timed + 1,
    link: initial.link + 1,
  });
  const agents = screen.getByTestId("agents-description");
  expect(withinWorking()).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Worker ticket" })).not.toHaveAccessibleDescription(
    /Session activity unknown/,
  );
  const before = commits.activity;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(57_000);
  });
  expect(withinWorking()).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Worker ticket" })).not.toHaveAccessibleDescription(
    /Session activity unknown/,
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  expect(withinWorking()).not.toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Worker ticket" })).toHaveAccessibleDescription(
    /Worker: Session activity unknown/,
  );
  expect(commits.agents).toBe(initial.agents + 1);
  expect(commits.activity).toBe(before + 1);
  expect(fetch).not.toHaveBeenCalled();
  function withinWorking() {
    return (
      [...agents.querySelectorAll("span")].find((element) => element.textContent === "working") ??
      null
    );
  }
  client.clear();
});

it("bounds hover and focus renders to related cards across lanes", () => {
  const renders = new Map<string, number>();
  const tickets = Array.from(
    { length: 60 },
    (_, i) =>
      ({
        id: `card-${i}`,
        description: "",
        stage_id: "open",
        latest_update: null,
        requested_by: "owner@example.com",
        last_position: 0,
        get title() {
          renders.set(this.id, (renders.get(this.id) ?? 0) + 1);
          return `Synthetic ${i}`;
        },
        labels: [],
        related_ids: i === 0 ? ["card-31"] : i === 2 ? ["card-0"] : [],
        comment_count: 0,
        updated_at: Date.now() / 1000,
      }) satisfies Ticket,
  );
  const client = new QueryClient();
  const board = (includeSource = true) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TicketCardRelationsProvider>
          <TicketCards
            tickets={tickets.slice(includeSource ? 0 : 1, 30)}
            unread={[]}
            selectedTicketId={null}
            emptyLabel="Empty"
          />
          <TicketCards
            tickets={tickets.slice(30)}
            unread={[]}
            selectedTicketId={null}
            emptyLabel="Empty"
          />
        </TicketCardRelationsProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(board());
  const cards = view.container.querySelectorAll<HTMLElement>('[data-slot="ticket-card"]');
  const changed = () =>
    [...renders]
      .filter(([, count]) => count > 0)
      .map(([id]) => id)
      .sort();
  renders.clear();
  fireEvent.mouseEnter(cards[0]);
  expect(changed()).toEqual(["card-2", "card-31"]);
  expect(cards[31]).toHaveClass("bg-muted/30");
  renders.clear();
  fireEvent.mouseLeave(cards[0]);
  expect(changed()).toEqual(["card-2", "card-31"]);
  renders.clear();
  fireEvent.focus(cards[0].querySelector("a")!);
  expect(changed()).toEqual(["card-2", "card-31"]);
  renders.clear();
  fireEvent.mouseEnter(cards[1]);
  expect(changed()).toEqual(["card-2", "card-31"]);
  expect(cards[31]).not.toHaveClass("bg-muted/30");
  renders.clear();
  fireEvent.mouseLeave(cards[1]);
  expect(changed()).toEqual(["card-2", "card-31"]);
  expect(cards[31]).toHaveClass("bg-muted/30");
  view.rerender(board(false));
  expect(cards[31]).not.toHaveClass("bg-muted/30");
  view.rerender(board());
  // Existing behavior: remount under a resting pointer leaves related highlight off until re-entry.
  expect(cards[31]).not.toHaveClass("bg-muted/30");
  fireEvent.mouseEnter(view.container.querySelector('[data-slot="ticket-card"]')!);
  expect(cards[31]).toHaveClass("bg-muted/30");
  client.clear();
});
