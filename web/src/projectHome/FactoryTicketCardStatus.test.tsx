// Guards that a stalled card shows its stall note and one Wake comment to the router, waits for the router's name, and shows neither on a moving card.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import type { Ticket, TicketCardStatus } from "@/lib/factoryApi";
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

describe("ticket card metadata", () => {
  it.each(["Meta", "Control", "middle"])(
    "keeps the native stretched link and href for %s-click",
    (modifier) => {
      renderCard({
        ...cardWith(null),
        labels: [{ key: "context", value: "Example label" }],
      });
      const link = screen.getByRole("link", { name: "Inbox filter by project" });
      const card = link.parentElement!;
      expect(link.tagName).toBe("A");
      expect(link).toHaveAttribute("href", "/?ticket=ticket-stuck");
      expect(link).toHaveClass("absolute", "inset-0", "pointer-events-auto");
      expect(card).not.toHaveAttribute("role");
      expect(card).toHaveClass("relative", "pointer-events-none");
      expect(card.querySelector("a button")).toBeNull();
      const labels = screen.getByRole("button", { name: "+1 labels" });
      expect(link).not.toContainElement(labels);
      expect(labels).toHaveClass("relative", "z-10", "pointer-events-auto");
      if (modifier === "middle") {
        expect(
          fireEvent(
            link,
            new MouseEvent("auxclick", { button: 1, bubbles: true, cancelable: true }),
          ),
        ).toBe(true);
      } else {
        expect(
          fireEvent.click(link, { metaKey: modifier === "Meta", ctrlKey: modifier === "Control" }),
        ).toBe(true);
      }
      expect(screen.getByRole("link", { name: "Inbox filter by project" })).toBe(link);
    },
  );

  it("puts the owner beside the ticket number above the title and omits the last comment", () => {
    renderCard({
      ...cardWith(null),
      owner_id: "lee.park@example.test",
      latest_update: "A comment that should stay in the ticket",
    });
    const card = screen.getByTestId("factory-ticket-card").parentElement!;
    const header = card.querySelector('[data-slot="ticket-card-header"]')!;
    const owner = header.querySelector('[data-slot="ticket-card-owner"]')!;
    expect(header.firstElementChild).toHaveTextContent("T-14");
    expect(header.lastElementChild).toBe(owner);
    expect(within(owner as HTMLElement).getByTestId("factory-avatar")).toHaveTextContent("LP");
    expect(owner).toHaveTextContent("Owner: Lee Park");
    expect(header.nextElementSibling).toHaveTextContent("Inbox filter by project");
    expect(screen.queryByText("A comment that should stay in the ticket")).toBeNull();
  });

  it.each(["hover", "focus", "tap"])(
    "shows the kind and every non-kind label in a popover opened by %s",
    async (input) => {
      const user = userEvent.setup();
      const presses = vi.fn();
      renderCard(
        {
          ...cardWith(null),
          labels: [
            { key: "kind", value: "bug" },
            { key: "assignee", value: "Builder" },
            { key: "approved", value: "reviewed commit" },
            { key: "gate-ok", value: "checked commit" },
            { key: "needs-human", value: "Pick a layout" },
          ],
          ask: { reason: "question", question: "Which layout?", responders: [] },
        },
        {
          linkProps: {
            onPointerDown: presses,
            onMouseDown: presses,
            onTouchStart: presses,
            onClick: presses,
            onKeyDown: presses,
          },
        },
      );
      expect(screen.getByText("bug")).toBeVisible();
      expect(screen.queryByTestId("factory-label-assignee")).toBeNull();
      expect(screen.queryByTestId("factory-label-approved")).toBeNull();
      expect(screen.queryByRole("dialog")).toBeNull();
      const trigger = screen.getByRole("button", { name: "+4 labels" });
      if (input === "hover") await user.hover(trigger);
      else if (input === "focus") {
        await user.tab();
        await user.tab();
        expect(trigger).toHaveFocus();
        presses.mockClear();
      } else {
        fireEvent.touchStart(trigger);
        fireEvent.click(trigger);
      }
      const list = await screen.findByRole("dialog", { name: "Ticket labels" });
      expect(within(list).getByText("assignee: Builder")).toBeVisible();
      expect(within(list).getByText("approved: reviewed commit")).toBeVisible();
      expect(within(list).getByText("gate-ok: checked commit")).toBeVisible();
      expect(within(list).getByText("needs-human: Pick a layout")).toBeVisible();
      expect(within(list).queryByText("kind: bug")).toBeNull();
      for (const target of [trigger, list]) {
        fireEvent.pointerDown(target);
        fireEvent.mouseDown(target);
        fireEvent.touchStart(target);
        fireEvent.click(target);
      }
      expect(presses).not.toHaveBeenCalled();
      if (input === "hover") {
        await user.unhover(trigger);
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
        return;
      }
      await user.keyboard("{Escape}");
      expect(screen.queryByRole("dialog")).toBeNull();
    },
  );

  it("omits the label count when the ticket has only a kind", () => {
    renderCard({ ...cardWith(null), labels: [{ key: "kind", value: "task" }] });
    expect(screen.getByText("task")).toBeVisible();
    expect(screen.queryByRole("button", { name: /labels/ })).toBeNull();
  });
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
