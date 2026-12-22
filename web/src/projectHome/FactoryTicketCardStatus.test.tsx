// Guards that a stalled card shows its stall note and one Wake comment to the router, waits for the router's name, and shows neither on a moving card.
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import type { Ticket, TicketCardStatus } from "@/lib/factoryApi";
import { fetchConversationById } from "@/hooks/useOpenSessionRow";
import { ApiError } from "@/lib/apiError";
import { FactoryCachedHarnessLabel } from "./FactoryHarnessLabel";
import { LEAD_IDENTITY_ID } from "@/lib/factoryApi";
import { CardStatusProvider, TicketCardStatusLine } from "./FactoryTicketCardStatus";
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
  expect(screen.getByTitle("Claude Code")).toHaveTextContent("Claude Code");
  expect(view.container.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
  expect(view.container).toHaveTextContent("Claude Codeworking");
  expect(view.container).not.toHaveTextContent("claude-native-ui");
  fireEvent.pointerMove(screen.getByTestId("factory-card-agents"), {
    pointerType: "mouse",
  });
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Claude Code");
  expect(screen.getByRole("tooltip")).not.toHaveTextContent("claude-native-ui");
  fireEvent.keyDown(document, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  act(() =>
    client.setQueryData(["session", "worker"], { id: "worker", harness: "future-harness" }),
  );
  expect(screen.getByTitle("Future Harness")).toHaveTextContent("Future Harness");
  expect(reads).toEqual([]);
  const cached = client.getQueryCache().find({ queryKey: ["session", "worker"], exact: true })!;
  act(() => cached.setState({ error: new ApiError("Access denied", 403, null), status: "error" }));
  expect(screen.queryByTitle("Future Harness")).toBeNull();
  act(() => cached.setState({ error: null, status: "success" }));
  expect(screen.getByTitle("Future Harness")).toBeInTheDocument();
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

it("hides cached harnesses after a session detail read is refused", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["session", "worker"], { id: "worker", harness: "claude-native" });
  client.setQueryData(["conversation-backfill", "worker"], {
    id: "worker",
    harness: "codex-native",
  });
  const reads: string[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    reads.push(String(input));
    return Response.json({ detail: "Access denied" }, { status: 403 });
  });
  render(
    <QueryClientProvider client={client}>
      <FactoryCachedHarnessLabel sessionId="worker" />
    </QueryClientProvider>,
  );
  expect(screen.getByTitle("Codex")).toBeInTheDocument();
  expect(reads).toEqual([]);
  await act(async () => {
    await expect(
      client.fetchQuery({
        queryKey: ["conversation-backfill", "worker"],
        queryFn: () => fetchConversationById("worker", client),
      }),
    ).rejects.toThrow("403");
  });
  expect(screen.queryByTitle("Codex")).toBeNull();
  expect(screen.queryByTitle("Claude Code")).toBeNull();
  expect(reads).toEqual([
    expect.stringContaining("/v1/sessions/worker?include_items=false&include_usage=false"),
  ]);
});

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
