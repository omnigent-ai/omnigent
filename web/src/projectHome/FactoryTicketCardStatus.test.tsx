// Guards that a stalled card shows its stall note and one Wake comment to the router, waits for the router's name, and shows neither on a moving card.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import type { Ticket, TicketCardStatus } from "@/lib/factoryApi";
import { fetchConversationById } from "@/hooks/useOpenSessionRow";
import { sessionQueryOptions } from "@/hooks/useSession";
import { fetchConversationsPage, fetchPinnedConversations } from "@/hooks/useConversations";
import { SessionUpdatesProvider } from "@/hooks/SessionUpdatesProvider";
import { wireListRow } from "@/test/sessionListWire";
import { FactoryCachedHarnessLabel } from "./FactoryHarnessLabel";
import { LEAD_IDENTITY_ID } from "@/lib/factoryApi";
import {
  CardStatusProvider,
  TicketCardStatusLine,
  TicketCardAgents,
} from "./FactoryTicketCardStatus";
import { TicketCard } from "./FactoryTicketCards";
import type { ComponentProps } from "react";

const nowSeconds = () => Math.floor(Date.now() / 1000);

function cardWith(stall: TicketCardStatus["stall"]) {
  const status: TicketCardStatus = {
    observed_at: nowSeconds(),
    wait: null,
    agents: [],
    agents_total: 0,
    agents_total_capped: false,
    stall,
  };
  return {
    id: "ticket-stuck",
    number: 14,
    title: "Inbox filter by project",
    description: "",
    stage_id: "in_progress",
    labels: [],
    latest_update: null,
    requested_by: null,
    comment_count: 0,
    last_position: 0,
    updated_at: nowSeconds(),
    card_status: status,
  } as Ticket;
}

interface NetworkOptions {
  /** The project's router; the Lead unless a custom role is named here. */
  router?: { id: string; name: string; active_session_id?: string | null };
  /** Other roles in the project, listed before the router. */
  others?: { id: string; name: string }[];
  /** Identities reads that fail before the first success. */
  identityFailures?: number;
  /** Comment posts that fail before the first success. */
  commentFailures?: number;
  /** Whether identities reads fail after the first success, as a failed refresh does. */
  identitiesThenFail?: boolean;
}

/** Answers the card's two requests and records each comment it posts. */
function stubNetwork({
  router = { id: LEAD_IDENTITY_ID, name: "Lead" },
  identityFailures = 0,
  commentFailures = 0,
  identitiesThenFail = false,
  others = [],
}: NetworkOptions = {}) {
  const comments: { url: string; text: string }[] = [];
  let identityReads = identityFailures;
  let commentPosts = commentFailures;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/identities")) {
        if (identityReads-- > 0 || (identitiesThenFail && identityReads < -1))
          return Response.json({ error: { message: "busy" } }, { status: 500 });
        return Response.json({
          data: [...others, { active_session_id: "session", ...router, router: true }],
          router_identity_id: router.id === LEAD_IDENTITY_ID ? null : router.id,
        });
      }
      if (url.includes("/comments") && init?.method === "POST") {
        const text = JSON.parse(String(init.body)).text;
        comments.push({ url, text });
        if (commentPosts-- > 0)
          return Response.json({ error: { message: "try again" } }, { status: 500 });
        return Response.json({ ticket: {}, comment: {} });
      }
      return new Response("not stubbed", { status: 500 });
    }),
  );
  return comments;
}

function renderCard(
  ticket: Ticket,
  {
    canEdit = true,
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
    linkProps,
  }: {
    canEdit?: boolean;
    client?: QueryClient;
    linkProps?: ComponentProps<typeof TicketCard>["linkProps"];
  } = {},
) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CardStatusProvider projectId="project" enabled visible canEdit={canEdit}>
          <ul>
            <TicketCard
              ticket={ticket}
              unread={false}
              cancelled={false}
              selected={false}
              linkProps={linkProps}
            />
          </ul>
        </CardStatusProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const WAKE_TEXT =
  "Wake from the board: this ticket has had no one on it for 2h. Please find out why and get it moving.";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("ticket card stall note", () => {
  it("shows the stall note and sends one Wake comment to the Lead", async () => {
    const comments = stubNetwork();
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }));
    expect(screen.getByText("Stalled · no one on this for 2h")).toBeInTheDocument();
    // Wake waits for the router's name, so the comment mentions the role that exists.
    const wake = await screen.findByRole("button", { name: "Wake the Lead" });
    await waitFor(() => expect(wake).toBeEnabled());
    fireEvent.click(wake);
    fireEvent.click(wake);
    expect(await screen.findByText("Wake sent to the Lead")).toBeInTheDocument();
    await waitFor(() => expect(comments).toHaveLength(1));
    expect(comments[0]).toEqual({
      url: expect.stringContaining("/tickets/ticket-stuck/comments"),
      text: `@Lead\n${WAKE_TEXT}`,
    });
  });

  it("explains why a stalled ticket cannot wake a stopped Lead", async () => {
    const comments = stubNetwork({
      router: { id: LEAD_IDENTITY_ID, name: "Lead", active_session_id: null },
    });
    renderCard(cardWith({ idle_since: nowSeconds() - 21 * 3600, after_s: 1800 }));
    expect(await screen.findByText("Lead has no active session")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Wake/ })).toBeNull();
    expect(comments).toHaveLength(0);
  });

  it("waits for a custom router's name, retries a failed identities read, and posts only then", async () => {
    const comments = stubNetwork({
      router: { id: "pm-role", name: "Product Manager" },
      identityFailures: 1,
    });
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }));
    const retry = await screen.findByRole("button", { name: "Retry" });
    // Without the router's name, Wake is disabled and nothing is sent.
    expect(screen.getByRole("button", { name: "Wake" })).toBeDisabled();
    expect(comments).toHaveLength(0);
    fireEvent.click(retry);
    const wake = await screen.findByRole("button", { name: "Wake Product Manager" });
    await waitFor(() => expect(wake).toBeEnabled());
    expect(comments).toHaveLength(0);
    fireEvent.click(wake);
    await waitFor(() => expect(comments).toHaveLength(1));
    expect(comments[0].text).toBe(`@Product Manager\n${WAKE_TEXT}`);
  });

  it("turns Wake off when a later router read fails, though an older router is cached", async () => {
    const comments = stubNetwork({ identitiesThenFail: true });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }), { client });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Wake the Lead" })).toBeEnabled(),
    );
    // The project's router may have changed; the cached one can't be trusted now.
    await client.refetchQueries();
    const wake = await screen.findByRole("button", { name: "Wake" });
    expect(wake).toBeDisabled();
    fireEvent.click(wake);
    expect(comments).toHaveLength(0);
  });

  // A draggable card starts a drag from presses on its link, so the buttons must keep theirs.
  it.each(["Wake the Lead", "Retry"])(
    "keeps a press on %s from reaching the card",
    async (name) => {
      stubNetwork(name === "Retry" ? { identityFailures: 1 } : {});
      const presses: string[] = [];
      const record = (kind: string) => () => void presses.push(kind);
      renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }), {
        linkProps: {
          onPointerDown: record("pointer"),
          onMouseDown: record("mouse"),
          onTouchStart: record("touch"),
        },
      });
      const button = await screen.findByRole("button", { name });
      await waitFor(() => expect(button).toBeEnabled());
      fireEvent.pointerDown(button);
      fireEvent.mouseDown(button);
      fireEvent.touchStart(button);
      expect(presses).toEqual([]);
    },
  );

  it("lets Wake be sent again after a rejected comment", async () => {
    const comments = stubNetwork({ commentFailures: 1 });
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }));
    const wake = await screen.findByRole("button", { name: "Wake the Lead" });
    await waitFor(() => expect(wake).toBeEnabled());
    fireEvent.click(wake);
    expect(await screen.findByText(/Couldn't wake the Lead: try again/)).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Wake the Lead" })).toBeEnabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Wake the Lead" }));
    expect(await screen.findByText("Wake sent to the Lead")).toBeInTheDocument();
    expect(comments.map((comment) => comment.text)).toEqual([
      `@Lead\n${WAKE_TEXT}`,
      `@Lead\n${WAKE_TEXT}`,
    ]);
  });

  it("withholds the note once its observation expires, and shows it again on a fresh read", () => {
    vi.useFakeTimers({
      toFake: ["Date", "setTimeout", "clearTimeout", "setInterval", "clearInterval"],
    });
    try {
      const start = Date.parse("2026-12-11T10:00:00Z");
      vi.setSystemTime(start);
      stubNetwork();
      // Received 29 min 50 s into a 30-minute limit: the limit passes 10 s after receipt.
      const observed = (receivedMs: number): Ticket => {
        const ticket = cardWith({ idle_since: start / 1000 - 1790, after_s: 1800 });
        return {
          ...ticket,
          card_status: {
            ...ticket.card_status!,
            observed_at: receivedMs / 1000,
            receivedAt: receivedMs,
          },
        };
      };
      const tree = (ticket: Ticket) => (
        <QueryClientProvider
          client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
        >
          <MemoryRouter>
            <CardStatusProvider projectId="project" enabled visible canEdit>
              <ul>
                <TicketCard ticket={ticket} unread={false} cancelled={false} selected={false} />
              </ul>
            </CardStatusProvider>
          </MemoryRouter>
        </QueryClientProvider>
      );
      const view = render(tree(observed(start)));
      const advance = (ms: number) => act(() => vi.advanceTimersByTime(ms));
      // Below the limit, the card shows neither the note nor Wake.
      advance(5_000);
      expect(screen.queryByTestId("factory-card-stall")).toBeNull();
      expect(screen.queryByRole("button", { name: /Wake/ })).toBeNull();
      advance(10_000);
      expect(screen.getByTestId("factory-card-stall")).toBeInTheDocument();
      // A minute after receipt the observation is expired: no note, no Wake, though the limit has passed.
      advance(46_000);
      expect(screen.queryByTestId("factory-card-stall")).toBeNull();
      expect(screen.queryByRole("button", { name: /Wake/ })).toBeNull();
      // A fresh read of the same idle ticket brings the note back.
      view.rerender(tree(observed(start + 61_000)));
      expect(screen.getByTestId("factory-card-stall")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  // The server blanks inline code and case-folds names, so neither of these resolves.
  it.each<[string, { id: string; name: string }[]]>([
    ["Ops `Lead`", []],
    ["Straße", []],
    ["İpek", []],
    // An older role named "ıris" would take a mention of the router "Iris".
    ["Iris", [{ id: "older-role", name: "ıris" }]],
  ])("disables Wake, with a reason, for router %s", async (name, others) => {
    const comments = stubNetwork({ router: { id: "ops-role", name }, others });
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }));
    expect(await screen.findByText(/can't @-mention this router's name/)).toBeInTheDocument();
    const wake = screen.getByRole("button", { name: "Wake" });
    expect(wake).toBeDisabled();
    fireEvent.click(wake);
    expect(comments).toHaveLength(0);
  });

  it("shows the stall note to a read-only viewer, with Wake disabled and nothing sent", async () => {
    const comments = stubNetwork();
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }), {
      canEdit: false,
    });
    expect(screen.getByText("Stalled · no one on this for 2h")).toBeInTheDocument();
    const wake = await screen.findByRole("button", { name: "Wake the Lead" });
    await waitFor(() => expect(wake).toBeDisabled());
    fireEvent.click(wake);
    expect(comments).toHaveLength(0);
  });
});

it("uses sign-off attention wording for a person wait with no responders", () => {
  const status = {
    ...cardWith(null).card_status!,
    wait: {
      kind: "person" as const,
      reason: "risk-ok",
      responders: [],
      raised_at: nowSeconds(),
      until: null,
    },
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CardStatusProvider projectId="project" enabled visible={false}>
        <TicketCardStatusLine
          status={status}
          ask={{ reason: "risk-ok", responders: [], question: null }}
        />
      </CardStatusProvider>
    </QueryClientProvider>,
  );
  expect(screen.getByTestId("factory-card-status-text")).toHaveTextContent(/^Sign-off needed$/);
});

it.each([true, undefined, false])(
  "keeps nameless agents in the avatar stack with redacted=%s",
  async (redacted) => {
    const ticket = cardWith(null);
    ticket.card_status = {
      ...ticket.card_status!,
      agents_total: 1,
      agents: [
        {
          session_id: "worker",
          name: null,
          identity_id: null,
          redacted,
          state: "unknown",
          last_update: null,
          raised_ask: false,
          can_respond: false,
        },
      ],
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ data: ticket.card_status!.agents })),
    );
    const view = renderCard(ticket);
    const stack = screen.getByTestId("factory-card-agents");
    expect(within(stack).getByTestId("factory-session-placeholder")).toHaveClass("bg-card-solid");
    expect(within(stack).queryByTestId("factory-card-agents-more")).toBeNull();
    expect(screen.queryByText(/^1 agent$/)).toBeNull();
    expect(view.container.querySelector(".sr-only")).toHaveTextContent("1 agent.");
    fireEvent.pointerMove(stack, { pointerType: "mouse" });
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("1 agent");
    await waitFor(() =>
      expect(tooltip).toHaveTextContent(
        redacted === false ? "Untitled session" : "1 more you can't open",
      ),
    );
  },
);

it("uses a cached Codex harness as a nameless agent's avatar without exposing its name or fetching", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient();
  client.setQueryData(["session", "worker"], {
    id: "worker",
    title: "Private worker title",
    harness: "codex-native",
  });
  const ticket = cardWith(null);
  ticket.card_status = {
    ...ticket.card_status!,
    agents_total: 1,
    agents: [
      {
        session_id: "worker",
        name: null,
        identity_id: null,
        redacted: true,
        state: "unknown",
        last_update: null,
        raised_ask: false,
        can_respond: false,
      },
    ],
  };
  const view = renderCard(ticket, { client });
  const stack = screen.getByTestId("factory-card-agents");
  const avatar = within(stack).getByTestId("factory-session-placeholder");
  expect(avatar).toHaveClass("bg-card-solid");
  expect(avatar.querySelector('[data-harness-icon="codex"]')).not.toBeNull();
  expect(avatar.querySelector(".lucide-bot")).toBeNull();
  expect(view.container).not.toHaveTextContent("Private worker title");
  expect(screen.queryByTitle("Codex")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it.each([
  { agents: null, total: 2, capped: false, overflow: "+1" },
  { agents: [], total: 2, capped: false, overflow: "+1" },
  { agents: null, total: 500, capped: true, overflow: "99+" },
])(
  "shows a bot avatar and $overflow when agents=$agents and total=$total",
  ({ agents, total, capped, overflow }) => {
    const ticket = cardWith(null);
    ticket.card_status = {
      ...ticket.card_status!,
      agents,
      agents_total: total,
      agents_total_capped: capped,
    };
    const view = renderCard(ticket);
    const stack = screen.getByTestId("factory-card-agents");
    expect(within(stack).getAllByTestId("factory-session-placeholder")).toHaveLength(1);
    expect(stack.querySelector(".lucide-bot")).not.toBeNull();
    expect(within(stack).getByTestId("factory-card-agents-more")).toHaveTextContent(overflow);
    expect(screen.queryByText(`${total}${capped ? "+" : ""} agents`)).toBeNull();
    expect(view.container.querySelector(".sr-only")).toHaveTextContent(
      `${total}${capped ? "+" : ""} agents.`,
    );
  },
);

it("shows a working session's loaded harness and icon without fetching its details", async () => {
  const reads: string[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    reads.push(String(input));
    return Response.json({ data: [] });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ticket = cardWith(null);
  ticket.card_status = {
    ...ticket.card_status!,
    agents_total: 1,
    agents: [
      {
        session_id: "worker",
        name: "claude-native-ui",
        identity_id: "engineer",
        redacted: false,
        state: "running",
        last_update: nowSeconds(),
        raised_ask: false,
        can_respond: false,
      },
    ],
  };
  client.setQueryData(["session", "worker"], {
    id: "worker",
    agentName: "claude-native-ui",
    harness: "claude-native",
  });
  const view = renderCard(ticket, { client });
  expect(
    within(screen.getByTestId("factory-card-agents")).getByTestId("factory-avatar"),
  ).toHaveTextContent("CC");
  expect(screen.getByTitle("Claude Code")).toHaveTextContent("Claude Code");
  expect(view.container.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
  expect(view.container).toHaveTextContent("Claude Codeworking");
  expect(view.container).not.toHaveTextContent("claude-native-ui");
  fireEvent.pointerMove(screen.getByTestId("factory-card-agents"), {
    pointerType: "mouse",
  });
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Claude Code");
  expect(screen.getByRole("tooltip")).not.toHaveTextContent("claude-native-ui");
  expect(screen.getByRole("tooltip").textContent?.match(/Claude Code/g)).toHaveLength(1);
  fireEvent.keyDown(document, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  act(() =>
    client.setQueryData(["session", "worker"], { id: "worker", harness: "future-harness" }),
  );
  expect(screen.getByTitle("Future Harness")).toHaveTextContent("Future Harness");
  expect(reads).toEqual([]);
  view.rerender(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CardStatusProvider projectId="project" enabled visible={false}>
          <ul>
            <TicketCard
              ticket={{
                ...ticket,
                card_status: {
                  ...ticket.card_status!,
                  agents: [{ ...ticket.card_status!.agents![0], name: null, redacted: true }],
                },
              }}
              unread={false}
              cancelled={false}
              selected={false}
            />
          </ul>
        </CardStatusProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  expect(screen.queryByTitle("Future Harness")).toBeNull();
});

it.each(["session", "conversation-backfill"])(
  "hides cached harnesses through refused and failed %s reads until recovery",
  async (source) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["session", "worker"], { id: "worker", harness: "claude-native" });
    client.setQueryData(["conversation-backfill", "worker"], {
      id: "worker",
      harness: "codex-native",
    });
    const reads: string[] = [];
    let code = 403;
    let proceed = Promise.resolve();
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      reads.push(String(input));
      await proceed;
      return code === 200
        ? Response.json({ id: "worker", labels: {}, harness: "codex-native", status: "running" })
        : Response.json({ detail: "Read failed" }, { status: code });
    });
    render(
      <QueryClientProvider client={client}>
        <FactoryCachedHarnessLabel sessionId="worker" />
      </QueryClientProvider>,
    );
    expect(screen.getByTitle("Codex")).toBeInTheDocument();
    expect(reads).toEqual([]);
    const refresh = async (status: number, recovered = false) => {
      code = status;
      let release = () => {};
      proceed = new Promise<void>((resolve) => {
        release = resolve;
      });
      let outcome: Promise<unknown> = Promise.resolve();
      await act(async () => {
        const read =
          source === "session"
            ? client.fetchQuery({ ...sessionQueryOptions("worker"), staleTime: 0 })
            : client.fetchQuery({
                queryKey: [source, "worker"],
                queryFn: () => fetchConversationById("worker", client),
                staleTime: 0,
              });
        outcome = read.then(
          () => null,
          (error: unknown) => error,
        );
      });
      if (code === 200) {
        if (recovered) expect(screen.getByTitle("Codex")).toBeInTheDocument();
        else expect(screen.queryByTitle("Codex")).toBeNull();
        expect(screen.queryByTitle("Claude Code")).toBeNull();
      }
      await act(async () => {
        release();
        if (code === 200) expect(await outcome).toBeNull();
        else expect(await outcome).toBeInstanceOf(Error);
      });
      if (code === 200) expect(screen.getByTitle("Codex")).toBeInTheDocument();
      else {
        expect(screen.queryByTitle("Codex")).toBeNull();
        expect(screen.queryByTitle("Claude Code")).toBeNull();
        act(() =>
          client.setQueryData(["session", "worker"], { id: "worker", harness: "claude-native" }),
        );
        expect(screen.queryByTitle("Codex")).toBeNull();
        expect(screen.queryByTitle("Claude Code")).toBeNull();
      }
    };
    await refresh(403);
    await refresh(500);
    await refresh(200);
    await refresh(200, true);
    expect(reads).toHaveLength(4);
    expect(reads.every((url) => url.includes("/v1/sessions/worker?include_items=false"))).toBe(
      true,
    );
  },
);

it.each(["conversations", "project-sessions", "pinned-conversations"])(
  "hides a %s-only harness after refusal until its source recovers",
  async (source) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const reads: string[] = [];
    class UpdatesSocket {
      static OPEN = 1;
      static instances: UpdatesSocket[] = [];
      readyState = 0;
      onopen: (() => void) | null = null;
      onmessage: ((event: MessageEvent) => void) | null = null;
      constructor() {
        UpdatesSocket.instances.push(this);
      }
      send() {}
      close() {
        this.readyState = 3;
      }
    }
    vi.stubGlobal("WebSocket", UpdatesSocket);
    let code = 200;
    let proceed = Promise.resolve();
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      if (String(input) === "/v1/info") return Response.json({ features: {} });
      reads.push(String(input));
      await proceed;
      return code === 200
        ? Response.json({
            data: [
              wireListRow("worker", {
                harness: "claude-native",
                labels: { "omnigent.pinned": "1" },
              }),
              wireListRow("other-worker", { labels: { "omnigent.pinned": "1" } }),
            ],
            has_more: false,
          })
        : Response.json({ detail: "Read failed" }, { status: code });
    });
    const queryKey =
      source === "project-sessions"
        ? [source, "project", "updated_at", false]
        : source === "conversations"
          ? [source, "", false]
          : [source];
    const refresh = () =>
      source === "pinned-conversations"
        ? client.fetchQuery({
            queryKey,
            queryFn: () => fetchPinnedConversations(false),
            staleTime: 0,
          })
        : client.fetchInfiniteQuery({
            queryKey,
            queryFn: () =>
              fetchConversationsPage({
                searchQuery: "",
                includeArchived: false,
                ...(source === "project-sessions" ? { project: "project" } : {}),
                queryClient: client,
              }),
            initialPageParam: undefined,
            getNextPageParam: () => undefined,
            staleTime: 0,
          });
    await refresh();
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SessionUpdatesProvider>
            <FactoryCachedHarnessLabel sessionId="worker" />
          </SessionUpdatesProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(UpdatesSocket.instances).toHaveLength(1));
    const socket = UpdatesSocket.instances[0];
    act(() => {
      socket.readyState = UpdatesSocket.OPEN;
      socket.onopen?.();
    });
    expect(screen.getByTitle("Claude Code")).toBeInTheDocument();
    await act(async () => {
      code = 403;
      await expect(refresh()).rejects.toBeInstanceOf(Error);
    });
    expect(screen.queryByTitle("Claude Code")).toBeNull();
    await act(async () => {
      code = 404;
      await expect(refresh()).rejects.toBeInstanceOf(Error);
    });
    expect(screen.queryByTitle("Claude Code")).toBeNull();
    act(() =>
      socket.onmessage?.({
        data: JSON.stringify({
          type: "changed",
          items: [
            wireListRow("other-worker", { status: "running", labels: { "omnigent.pinned": "1" } }),
          ],
        }),
      } as MessageEvent),
    );
    expect(screen.queryByTitle("Claude Code")).toBeNull();
    const data = client.getQueryData<{
      pages?: { data: { id: string; status: string }[] }[];
      conversations?: { id: string; status: string }[];
    }>(queryKey);
    expect(
      (data?.conversations ?? data?.pages?.[0].data)?.find((row) => row.id === "other-worker")
        ?.status,
    ).toBe("running");
    expect(client.getQueryState(queryKey)?.status).toBe("success");
    let release = () => {};
    proceed = new Promise<void>((resolve) => {
      release = resolve;
    });
    code = 200;
    let recovery: Promise<unknown> = Promise.resolve();
    await act(async () => {
      recovery = refresh();
    });
    expect(screen.queryByTitle("Claude Code")).toBeNull();
    await act(async () => {
      release();
      await recovery;
    });
    expect(screen.getByTitle("Claude Code")).toBeInTheDocument();
    expect(reads).toHaveLength(4);
    expect(reads.every((url) => url.startsWith("/v1/sessions?"))).toBe(true);
    client.clear();
  },
);

it("does not reread a label's snapshot for unrelated cache updates", () => {
  const client = new QueryClient();
  client.setQueryData(["session", "worker"], { id: "worker", harness: "claude-native" });
  const snapshotReads = vi.spyOn(client, "getQueryState");
  const labelReads = () =>
    snapshotReads.mock.calls.filter(([key]) => key[0] === "session" && key[1] === "worker").length;
  render(
    <QueryClientProvider client={client}>
      <FactoryCachedHarnessLabel sessionId="worker" />
    </QueryClientProvider>,
  );
  expect(screen.getByTitle("Claude Code")).toBeInTheDocument();
  const before = labelReads();
  expect(before).toBeGreaterThan(0);
  act(() => {
    client.setQueryData(["unrelated"], "updated");
    client.setQueryData(["conversations", "", false], {
      pages: [{ data: [{ id: "another-worker", harness: "codex-native" }] }],
      pageParams: [],
    });
    client.setQueryData(["pinned-conversations"], {
      conversations: [{ id: "another-worker", harness: "codex-native" }],
    });
    client.setQueryData(["session", "another-worker"], { harness: "codex-native" });
    client.setQueryData(["conversation-backfill", "another-worker"], { harness: "codex-native" });
  });
  expect(labelReads()).toBe(before);
  expect(screen.getByTitle("Claude Code")).toBeInTheDocument();
  act(() => {
    client.setQueryData(["session", "worker"], { id: "worker", harness: "codex-native" });
  });
  expect(labelReads()).toBeGreaterThan(before);
  expect(screen.getByTitle("Codex")).toBeInTheDocument();
  snapshotReads.mockRestore();
});

it("bounds working labels and keeps stalled agents and accessible names consistent", () => {
  const client = new QueryClient();
  const status = {
    ...cardWith(null).card_status!,
    agents_total: 3,
    agents: ["first", "second", "third"].map((id) => ({
      session_id: id,
      name: id,
      identity_id: id,
      redacted: false,
      state: "running" as const,
      last_update: nowSeconds(),
      raised_ask: false,
      can_respond: false,
    })),
  };
  for (const agent of status.agents)
    client.setQueryData(["session", agent.session_id], {
      id: agent.session_id,
      harness: "claude-native",
    });
  let activityMark = false;
  const tree = () => (
    <QueryClientProvider client={client}>
      <CardStatusProvider projectId="project" enabled visible={false}>
        <TicketCardAgents ticketId="ticket" status={status} activityMark={activityMark} />
      </CardStatusProvider>
    </QueryClientProvider>
  );
  const view = render(tree());
  expect(screen.queryAllByText("working")).toHaveLength(1);
  expect(screen.getByText("working").closest('[aria-hidden="true"]')).not.toBeNull();
  // jsdom has no layout: preserve the avatar stack's non-shrinking wrapper explicitly.
  expect(screen.getByTestId("factory-card-agents").parentElement).toHaveClass("shrink-0");
  expect(view.container.querySelector(".sr-only")).toHaveTextContent("first: running");
  expect(view.container.querySelector(".sr-only")).toHaveTextContent("Claude Code");
  activityMark = true;
  view.rerender(tree());
  expect(view.container.querySelector(".sr-only")?.textContent?.trim()).toBe("3 agents.");
  status.agents[0].last_update = nowSeconds() - 31 * 60;
  view.rerender(tree());
  expect(screen.getAllByText("working")).toHaveLength(1);
  status.agents[1].last_update = nowSeconds() - 31 * 60;
  status.agents[2].last_update = nowSeconds() - 31 * 60;
  view.rerender(tree());
  expect(screen.queryByText("working")).toBeNull();
});
