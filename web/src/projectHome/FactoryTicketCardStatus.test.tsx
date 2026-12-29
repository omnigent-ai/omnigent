// Guards live card status, stall recovery, visible priority and prompt waits without extra ticket reads.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { computeAccessibleDescription } from "dom-accessibility-api";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { Profiler } from "react";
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
import { TicketCard, TicketCards } from "./FactoryTicketCards";
import { useNewSessionHotkey } from "@/hooks/useNewSessionHotkey";
import { useSettingsHotkey } from "@/hooks/useSettingsHotkey";
import { fitTicketLabels } from "./factoryTicketLabelFit";
import { installResizableWidth } from "@/test/resizableWidth";
import type { ComponentProps } from "react";

const nowSeconds = () => Math.floor(Date.now() / 1000);

function cardWith(stall: TicketCardStatus["stall"], states: string[] = []) {
  const status: TicketCardStatus = {
    observed_at: nowSeconds(),
    wait: null,
    agents: states.map((state, index) => ({
      session_id: `worker-${index}`,
      name: `Worker ${index}`,
      state,
      last_update: null,
      raised_ask: false,
      can_respond: false,
    })),
    agents_total: states.length,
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

function CardLocation() {
  const location = useLocation();
  return (
    <output data-testid="card-location">
      {location.pathname}
      {location.search}
    </output>
  );
}

function CardHotkeys() {
  useNewSessionHotkey(true, false);
  useSettingsHotkey(true, false);
  return null;
}

function renderCard(
  ticket: Ticket | Ticket[],
  {
    canEdit = true,
    enabled = true,
    unread = false,
    cancelled = false,
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
    linkProps,
    onRender,
    hotkeys = false,
  }: {
    canEdit?: boolean;
    enabled?: boolean;
    unread?: boolean;
    cancelled?: boolean;
    client?: QueryClient;
    linkProps?: ComponentProps<typeof TicketCard>["linkProps"];
    onRender?: ComponentProps<typeof Profiler>["onRender"];
    hotkeys?: boolean;
  } = {},
) {
  const card = (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        {hotkeys && <CardHotkeys />}
        <CardStatusProvider projectId="project" enabled={enabled} visible canEdit={canEdit}>
          <ul>
            {(Array.isArray(ticket) ? ticket : [ticket]).map((item) => (
              <TicketCard
                key={item.id}
                ticket={item}
                unread={unread}
                cancelled={cancelled}
                selected={false}
                linkProps={linkProps}
              />
            ))}
          </ul>
        </CardStatusProvider>
        <CardLocation />
      </MemoryRouter>
    </QueryClientProvider>
  );
  return render(
    onRender ? (
      <Profiler id="card" onRender={onRender}>
        {card}
      </Profiler>
    ) : (
      card
    ),
  );
}

const WAKE_TEXT =
  "Wake from the board: this ticket has had no one on it for 2h. Please find out why and get it moving.";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** Only the chip geometry varies; the shared primitive drives observer notifications. */
function installLabelWidths() {
  const resize = installResizableWidth(90);
  const rect = HTMLElement.prototype.getBoundingClientRect;
  const base = vi.mocked(rect).getMockImplementation()!;
  vi.mocked(rect).mockImplementation(function (this: HTMLElement) {
    const measured = base.call(this);
    if (this.hasAttribute("data-overflow-measure")) return { ...measured, width: 60 };
    if (this.parentElement?.hasAttribute("data-label-measure"))
      return { ...measured, width: this.textContent === "bug" ? 40 : 100 };
    return measured;
  });
  return resize;
}

describe("label fitting", () => {
  it.each([
    {
      name: "two exact rows",
      widths: [47, 47, 100],
      width: 100,
      gap: 6,
      overflow: [60, 60, 60],
      expected: 3,
    },
    {
      name: "reserve overflow space",
      widths: [100, 100, 100],
      width: 100,
      gap: 6,
      overflow: [60, 60, 60],
      expected: 1,
    },
    {
      name: "count changes overflow width",
      widths: [100, 40, 100],
      width: 100,
      gap: 6,
      overflow: [54, 65, 65],
      expected: 2,
    },
    {
      name: "gap wraps overflow",
      widths: [100, 40, 100],
      width: 100,
      gap: 7,
      overflow: [54, 65, 65],
      expected: 1,
    },
    {
      name: "four labels with an over-wide assignee use both rows",
      widths: [40, 500, 95, 100],
      width: 210,
      gap: 6,
      overflow: [60, 60, 60, 60],
      expected: 4,
    },
    {
      name: "capped labels reserve overflow on the second row",
      widths: [40, 500, 95, 100, 90],
      width: 210,
      gap: 6,
      overflow: [60, 60, 60, 60, 60],
      expected: 3,
    },
    {
      name: "fractional widths keep overflow out of a third row",
      widths: [61.5, 500, 100.8, 102.9],
      width: 209.6,
      gap: 6,
      overflow: [60, 60, 60, 60],
      expected: 3,
    },
  ])("fits $name", ({ widths, width, gap, overflow, expected }) => {
    expect(fitTicketLabels(widths, width, gap, overflow)).toBe(expected);
  });
});

describe("ticket card metadata", () => {
  it.each([
    { priority: undefined, name: "Legacy", bars: 0, shown: false },
    { priority: 0, name: "None", bars: 0, shown: false },
    { priority: 1, name: "Urgent", bars: 0, shown: true },
    { priority: 2, name: "High", bars: 3, shown: true },
    { priority: 3, name: "Medium", bars: 2, shown: true },
    { priority: 4, name: "Low", bars: 1, shown: true },
    { priority: 5, name: "Unknown", bars: 0, shown: false },
  ] as const)(
    "renders list priority $name once in the link description",
    ({ priority, name, bars, shown }) => {
      renderCard({ ...cardWith(null), priority }, { enabled: false });
      const link = screen.getByRole("link", { name: "Inbox filter by project" });
      if (!shown) {
        expect(screen.queryByText(/^Priority:/)).toBeNull();
        expect(link).not.toHaveAccessibleDescription(/Priority/);
      } else {
        const metadata = screen.getByText(`Priority: ${name}`).parentElement!;
        const icon = metadata.querySelector("svg")!;
        expect(icon).toBeVisible();
        expect(link).toHaveAccessibleDescription(new RegExp(`Priority: ${name}`));
        expect(
          computeAccessibleDescription(link).match(new RegExp(`\\b${name}\\b`, "g")),
        ).toHaveLength(1);
        expect(icon).toHaveAttribute("aria-hidden", "true");
        expect(screen.queryByRole("img", { name })).toBeNull();
        if (priority === 1) {
          expect(icon).toHaveClass("text-warning!");
          expect(icon.querySelector('rect[fill="currentColor"]')).not.toBeNull();
        } else {
          expect(icon.querySelectorAll("rect")).toHaveLength(3);
          expect(icon.querySelectorAll('rect[fill="currentColor"]')).toHaveLength(bars);
        }
      }
    },
  );

  it.each(["Meta", "Control", "middle"])(
    "keeps the native stretched link and href for %s-click",
    (modifier) => {
      installLabelWidths();
      renderCard({
        ...cardWith(null),
        labels: [
          { key: "priority", value: "Visible" },
          { key: "context", value: "Example label" },
          { key: "note", value: "" },
        ],
      });
      const link = screen.getByRole("link", { name: "Inbox filter by project" });
      const card = link.parentElement!;
      expect(link.tagName).toBe("A");
      expect(link).toHaveAttribute("href", "/?ticket=ticket-stuck");
      expect(link).toHaveClass("absolute", "inset-0", "pointer-events-auto");
      expect(card).not.toHaveAttribute("role");
      expect(card).toHaveClass("relative", "isolate", "pointer-events-none");
      expect(card.querySelector("a button")).toBeNull();
      const labels = screen.getByRole("button", { name: "+2 labels" });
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

  it.each([
    [true, 6, false, "Agents (6): Builder, Reviewer, Untitled session and 3 more"],
    [true, 6, true, "Agents (6+): Builder, Reviewer, Untitled session and 3+ more"],
    [false, 4, false, ""],
  ] as const)(
    "summarizes row hover details and the agents tooltip with status enabled=%s, total=%s, capped=%s",
    async (enabled, total, capped, agents) => {
      const ticket = cardWith(null);
      const running = {
        session_id: "worker",
        name: "Builder",
        state: "running",
        last_update: null,
        raised_ask: false,
        can_respond: false,
      };
      renderCard(
        {
          ...ticket,
          owner_id: "lee.park@example.test",
          card_status: {
            ...ticket.card_status!,
            wait: {
              kind: "sign_off",
              reason: "product-ok",
              until: null,
              responders: [],
              raised_at: null,
            },
            agents: [
              running,
              { ...running, session_id: "reviewer", name: "Reviewer", state: "idle" },
              { ...running, session_id: "untitled", name: null, state: "idle", redacted: false },
              { ...running, session_id: "extra", name: "Another agent", state: "idle" },
              { ...running, session_id: "private", name: null, state: "idle", redacted: true },
            ],
            agents_total: total,
            agents_total_capped: capped,
          },
        },
        { enabled },
      );
      const link = screen.getByRole("link", { name: "Inbox filter by project" });
      expect(link).toHaveAttribute(
        "title",
        enabled
          ? `Owner: Lee Park\nBuilder · working\nWaiting on product approval\n${agents}`
          : "Owner: Lee Park",
      );
      if (enabled) {
        expect(screen.getByTestId("factory-card-status-text")).not.toHaveAttribute("title");
        // The stack sits above the card link, so only its styled tooltip shows there.
        const trigger = screen.getByTestId("factory-card-agents").parentElement!;
        const overlay = trigger.querySelector("a")!;
        expect(trigger).toHaveClass("pointer-events-auto", "relative", "z-10");
        expect(trigger).not.toHaveAttribute("title");
        expect(overlay).not.toHaveAttribute("title");
        if (!capped) {
          // Its own ticket link carries presses, out of the tab order.
          expect(overlay).toHaveAttribute("href", link.getAttribute("href"));
          expect(overlay).toHaveAttribute("tabindex", "-1");
          const user = userEvent.setup();
          await user.hover(overlay);
          expect(await screen.findByRole("tooltip")).toHaveTextContent(agents);
          await user.click(overlay);
          expect(screen.getByTestId("card-location")).toHaveTextContent("/?ticket=ticket-stuck");
        }
      } else {
        expect(screen.queryByTestId("factory-card-agents")).toBeNull();
        expect(link.parentElement!.querySelector('[data-slot="tooltip-trigger"]')).toBeNull();
      }
    },
  );

  it("ages the native title without rendering the rest of the card on clock ticks", () => {
    vi.useFakeTimers();
    try {
      const ticket = cardWith(null);
      let cardTitleReads = 0;
      renderCard({
        ...ticket,
        // Reading the title observes the card render without replacing any component.
        get title() {
          cardTitleReads++;
          return ticket.title;
        },
        card_status: {
          ...ticket.card_status!,
          receivedAt: Date.now(),
          agents: [
            {
              session_id: "worker",
              name: "Builder",
              state: "running",
              last_update: null,
              raised_ask: false,
              can_respond: false,
            },
          ],
          agents_total: 1,
        },
      });
      const link = screen.getByRole("link", { name: "Inbox filter by project" });
      const initialTitleReads = cardTitleReads;
      expect(initialTitleReads).toBeGreaterThan(0);
      expect(link).toHaveAttribute("title", "Builder · working\nAgents (1): Builder");
      act(() => vi.advanceTimersByTime(1_000));
      expect(cardTitleReads).toBe(initialTitleReads);
      act(() => vi.advanceTimersByTime(60_000));
      expect(link).toHaveAttribute("title", "Session activity unknown\nAgents (1): Builder");
      expect(cardTitleReads).toBe(initialTitleReads);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows text chips in order, recomputes overflow on resize and disconnects on unmount", () => {
    const resize = installLabelWidths();
    const observe = vi.spyOn(ResizeObserver.prototype, "observe");
    const onRender = vi.fn();
    const view = renderCard(
      {
        ...cardWith(null),
        labels: [
          { key: "assignee", value: "Builder", retired: true },
          { key: "kind", value: "bug" },
          { key: "approved", value: "checked" },
          { key: "context", value: "" },
        ],
      },
      { onRender },
    );
    const rows = document.querySelector<HTMLElement>('[data-slot="ticket-card-label-rows"]')!;
    const labelObserver = observe.mock.contexts[
      observe.mock.calls.findIndex(([target]) => target === rows)
    ] as ResizeObserver;
    const disconnect = vi.spyOn(labelObserver, "disconnect");
    expect(rows).toHaveClass("flex-wrap", "overflow-hidden", "max-h-[3.375rem]");
    expect(rows).toHaveTextContent("bug+3 labels");
    const commits = onRender.mock.calls.length;
    resize(90);
    expect(onRender).toHaveBeenCalledTimes(commits);
    fireEvent.focus(screen.getByRole("button", { name: "+3 labels" }));
    expect(within(screen.getByRole("dialog")).getAllByRole("listitem")).toHaveLength(3);
    expect(within(screen.getByRole("dialog")).queryByText("kind: bug")).toBeNull();
    resize(500);
    expect(screen.queryByRole("button", { name: /labels/ })).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect([...rows.children].map((chip) => chip.textContent)).toEqual([
      "bug",
      "assignee: Builder (retired)",
      "approved: checked",
      "context",
    ]);
    for (const chip of rows.children) {
      expect(chip).toHaveStyle({ maxWidth: "60%" });
      expect(chip.firstElementChild).toHaveClass("truncate");
    }
    expect(rows.children[1]).not.toHaveAttribute("title");
    expect(
      screen.getByRole("link", { name: "Inbox filter by project" }),
    ).toHaveAccessibleDescription(
      /3 labels: assignee: Builder \(retired\), approved: checked, context/,
    );
    expect(rows.querySelector("svg")).toBeNull();
    resize(90);
    expect(screen.getByRole("button", { name: "+3 labels" })).toBeVisible();
    view.unmount();
    expect(disconnect).toHaveBeenCalledTimes(1);
    resize(500);
    expect(screen.queryByRole("button", { name: /labels/ })).toBeNull();
  });

  it("shows each chip's full text in a styled tooltip on hover and keeps ticket navigation", async () => {
    const resize = installLabelWidths();
    const user = userEvent.setup();
    renderCard({
      ...cardWith(null),
      labels: [
        { key: "context", value: "Full text of a long label" },
        { key: "priority", value: "High" },
      ],
    });
    const rows = document.querySelector<HTMLElement>('[data-slot="ticket-card-label-rows"]')!;
    resize(500);
    const chipLink = rows.querySelector("a")!;
    expect(chipLink).not.toBeNull();
    expect(chipLink).toHaveClass("pointer-events-auto", "absolute", "inset-0", "z-10");
    // The chip itself takes the pointer above the card link, or its tooltip never opens.
    expect(chipLink.parentElement).toHaveClass("pointer-events-auto", "relative", "z-10");
    await user.hover(chipLink);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "context: Full text of a long label",
    );
    expect(screen.getByRole("tooltip").closest('[data-slot="tooltip-content"]')).toHaveClass(
      "max-w-72",
      "whitespace-pre-wrap",
      "wrap-anywhere",
    );
    expect(chipLink).not.toHaveAttribute("title");
    expect(chipLink.parentElement).not.toHaveAttribute("title");
    expect(chipLink).toHaveAttribute("href", "/?ticket=ticket-stuck");
    expect(chipLink).toHaveAttribute("tabindex", "-1");
    expect(screen.getAllByRole("link")).toHaveLength(1);
    expect(screen.getByRole("link")).toHaveAccessibleDescription(
      /2 labels: context: Full text of a long label, priority: High/,
    );
    const nextChipLink = rows.querySelectorAll("a")[1];
    await user.unhover(chipLink);
    await user.hover(nextChipLink);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("priority: High");
    expect(screen.getByRole("tooltip")).not.toHaveTextContent("context:");
    await user.unhover(nextChipLink);
    await user.click(chipLink);
    expect(screen.getByTestId("card-location")).toHaveTextContent("/?ticket=ticket-stuck");
  });

  it.each(["hover", "focus", "tap"])(
    "shows fitting labels and opens the hidden labels by %s",
    async (input) => {
      installLabelWidths();
      const user = userEvent.setup();
      const presses = vi.fn();
      renderCard(
        [
          {
            ...cardWith(null),
            labels: [
              { key: "kind", value: "bug" },
              { key: "assignee", value: "Builder", retired: true },
              { key: "approved", value: "reviewed commit" },
              { key: "gate-ok", value: "checked commit" },
              { key: "needs-human", value: "Pick a layout" },
              { key: "context", value: "" },
            ],
            ask: { reason: "question", question: "Which layout?", responders: [] },
          },
          {
            ...cardWith(null),
            id: "other-ticket",
            title: "Another ticket",
            labels: [
              { key: "priority", value: "Visible" },
              { key: "context", value: "Other card" },
              { key: "note", value: "" },
            ],
          },
        ],
        {
          hotkeys: input === "focus",
          linkProps: {
            onPointerDown: presses,
            onMouseDown: presses,
            onTouchStart: presses,
            onClick: presses,
            onKeyDown: presses,
          },
        },
      );
      expect(
        within(
          document.querySelector('[data-slot="ticket-card-label-rows"]')! as HTMLElement,
        ).getByText("bug"),
      ).toBeVisible();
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
        await user.pointer({ target: trigger, keys: "[TouchA]" });
      }
      const list = await screen.findByRole("dialog", { name: "Ticket labels" });
      expect(within(list).getByText("assignee: Builder (retired)")).toBeVisible();
      expect(within(list).getByText("approved: reviewed commit")).toBeVisible();
      expect(within(list).getByText("gate-ok: checked commit")).toBeVisible();
      expect(within(list).queryByText("needs-human: Pick a layout")).toBeNull();
      expect(within(list).getByText("context", { exact: true })).toBeVisible();
      expect(within(list).queryByText("context:")).toBeNull();
      expect(within(list).queryByText("kind: bug")).toBeNull();
      for (const event of ["pointerDown", "mouseDown", "touchStart", "click"] as const)
        fireEvent[event](list);
      expect(presses).not.toHaveBeenCalled();
      const card = screen.getByRole("link", { name: "Inbox filter by project" });
      expect(card).toHaveAccessibleDescription(/4 labels/);
      expect(card).toHaveAccessibleDescription(/assignee: Builder \(retired\)/);
      expect(card).not.toHaveAccessibleDescription(/\+4/);
      if (input === "hover") {
        await user.unhover(trigger);
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      } else if (input === "focus") {
        for (const target of [trigger, list]) {
          act(() => target.focus());
          expect(target).toHaveFocus();
          fireEvent.keyDown(target, { key: ",", code: "Comma", ctrlKey: true, altKey: true });
          expect(screen.getByTestId("card-location")).toHaveTextContent(/^\/settings$/);
          fireEvent.keyDown(target, { key: "O", code: "KeyO", ctrlKey: true, shiftKey: true });
          expect(screen.getByTestId("card-location")).toHaveTextContent(/^\/$/);
        }
        act(() => trigger.focus());
        await user.click(trigger);
        expect(list).toBeVisible();
        await user.click(trigger);
        expect(screen.queryByRole("dialog")).toBeNull();
        await user.keyboard("{Enter}");
        expect(screen.getByRole("dialog")).toBeVisible();
        await user.keyboard("{Escape}");
        expect(screen.queryByRole("dialog")).toBeNull();
        await user.keyboard("{Enter}");
        expect(screen.getByRole("dialog")).toBeVisible();
        await user.keyboard(" ");
        expect(screen.queryByRole("dialog")).toBeNull();
        await user.keyboard("{Enter}");
        act(() => screen.getByRole("dialog").focus());
        await user.keyboard("{Escape}");
        expect(screen.queryByRole("dialog")).toBeNull();
      } else {
        await user.pointer({ target: trigger, keys: "[TouchA]" });
        expect(screen.queryByRole("dialog")).toBeNull();
        await user.pointer({ target: trigger, keys: "[TouchA]" });
        const firstList = screen.getByRole("dialog");
        const otherTrigger = screen.getByRole("button", { name: "+2 labels" });
        await user.pointer({ target: otherTrigger, keys: "[TouchA]" });
        const otherList = screen.getByRole("dialog", { name: "Ticket labels" });
        expect(firstList).not.toBeInTheDocument();
        expect(within(otherList).getByText("context: Other card")).toBeVisible();
        expect(trigger).toHaveAttribute("aria-expanded", "false");
        expect(otherTrigger).toHaveAttribute("aria-expanded", "true");
        expect(presses).not.toHaveBeenCalled();
        await user.pointer({ target: screen.getByTestId("card-location"), keys: "[TouchA]" });
        expect(screen.queryByRole("dialog")).toBeNull();
        expect(otherTrigger).toHaveAttribute("aria-expanded", "false");
      }
      expect(screen.getByTestId("card-location")).toHaveTextContent(/^\/$/);
    },
  );

  it("describes the number, owner, ask, full kind, comments, unread and cancellation", () => {
    const kind = "A kind with enough text to truncate in a narrow card";
    renderCard(
      {
        ...cardWith(null),
        owner_id: "lee.park@example.test",
        latest_update: "A comment that should stay in the ticket",
        labels: [{ key: "kind", value: kind }],
        ask: { reason: "question", question: "Which layout?", responders: [] },
        comment_count: 2,
      },
      { unread: true, cancelled: true },
    );
    const link = screen.getByRole("link", { name: "Inbox filter by project" });
    expect(link).toHaveAccessibleName("Inbox filter by project");
    for (const text of [
      /T-14/,
      /Owner: Lee Park/,
      /Response needed/,
      /2 comments/,
      /Unread/,
      /Cancelled/,
    ])
      expect(link).toHaveAccessibleDescription(text);
    expect(link).toHaveAccessibleDescription(new RegExp(`Kind: ${kind}`));
    expect(screen.queryByRole("button", { name: /labels/ })).toBeNull();
    expect(screen.queryByText("A comment that should stay in the ticket")).toBeNull();
    const header = link.parentElement!.querySelector('[data-slot="ticket-card-header"]')!;
    const owner = link.parentElement!.querySelector<HTMLElement>(
      '[data-slot="ticket-card-owner"]',
    )!;
    expect(header.firstElementChild).toHaveTextContent("T-14");
    expect(header).not.toContainElement(owner);
    expect(owner.previousElementSibling?.id).toMatch(/-updated$/);
    expect(owner.parentElement?.lastElementChild).toBe(owner);
    expect(within(owner).getByTestId("factory-avatar")).toHaveTextContent("LP");
    expect(header.nextElementSibling).toHaveTextContent("Inbox filter by project");
    for (const id of link.getAttribute("aria-describedby")!.split(" ")) {
      expect(document.getElementById(id)).not.toBeNull();
      expect(document.getElementById(id)).not.toHaveTextContent(/^$/);
    }
    expect(link.getAttribute("aria-describedby")).not.toMatch(
      /-(?:activity|status|agents|stall|needs|labels)(?: |$)/,
    );
  });

  it.each([false, true])("keeps the needs-human cue visible with status enabled=%s", (enabled) => {
    renderCard(
      {
        ...cardWith(null),
        labels: [
          { key: "needs-human", value: "Choose a layout" },
          { key: "context", value: "" },
        ],
        ask: { reason: "question", question: "Which layout?", responders: [] },
      },
      { enabled },
    );
    const link = screen.getByRole("link", { name: "Inbox filter by project" });
    if (enabled) {
      expect(screen.getByTestId("factory-card-waiting")).toBeVisible();
      expect(screen.queryByTestId("factory-label-needs")).toBeNull();
      expect(link).toHaveAccessibleDescription(/Response needed/);
    } else {
      expect(screen.getByTestId("factory-label-needs")).toHaveTextContent("Needs a person");
      expect(screen.queryByTestId("factory-card-waiting")).toBeNull();
      expect(link).toHaveAccessibleDescription(/Needs a person.*Choose a layout/);
    }
    const rows = link.parentElement!.querySelector<HTMLElement>(
      '[data-slot="ticket-card-label-rows"]',
    )!;
    expect(within(rows).getByText("context", { exact: true })).toBeVisible();
    expect(rows).toHaveClass("flex-wrap", "overflow-hidden", "max-h-[3.375rem]");
    expect(rows).not.toHaveTextContent("needs-human");
    expect(screen.queryByRole("button", { name: /labels?/ })).toBeNull();
  });

  it("keeps metadata wrappers transparent to presses on the stretched link", () => {
    const ticket = cardWith(null);
    renderCard({
      ...ticket,
      owner_id: "lee.park@example.test",
      ask: { reason: "question", question: "Which layout?", responders: [] },
      card_status: {
        ...ticket.card_status!,
        agents: [
          {
            session_id: "worker",
            name: "Builder",
            state: "running",
            last_update: nowSeconds(),
            raised_ask: false,
            can_respond: false,
          },
        ],
        agents_total: 1,
      },
    });
    const link = screen.getByRole("link", { name: "Inbox filter by project" });
    const card = link.parentElement!;
    expect(card).toHaveClass(
      "pointer-events-none",
      "[&_button]:pointer-events-auto",
      "[&_button]:relative",
      "[&_button]:z-10",
    );
    expect(link).toHaveClass("absolute", "inset-0", "pointer-events-auto");
    const owner = card.querySelector<HTMLElement>('[data-slot="ticket-card-owner"]')!;
    for (const target of [
      owner,
      ...["waiting", "activity"].map((part) => screen.getByTestId(`factory-card-${part}`)),
    ]) {
      for (
        let element: HTMLElement | null = target;
        element !== card;
        element = element!.parentElement
      ) {
        expect(element!.className).not.toMatch(/(?:^|\s|:)pointer-events-auto(?:$|\s)/);
        expect(element!.style.pointerEvents).not.toBe("auto");
      }
    }
  });

  it("keeps the hidden list open between trigger and content while scrolling", () => {
    installLabelWidths();
    renderCard({
      ...cardWith(null),
      labels: [
        { key: "priority", value: "Visible" },
        { key: "context", value: "" },
        { key: "note", value: "" },
      ],
    });
    const trigger = screen.getByRole("button", { name: "+2 labels" });
    fireEvent.mouseEnter(trigger);
    const list = screen.getByRole("dialog", { name: "Ticket labels" });
    expect(trigger).toHaveAttribute("aria-controls", list.id);
    expect(document.getElementById(trigger.getAttribute("aria-controls")!)).toBe(list);
    expect(within(list).getByText("context", { exact: true })).toBeVisible();
    expect(within(list).queryByText("context:")).toBeNull();
    fireEvent.mouseLeave(trigger, { relatedTarget: list });
    fireEvent.mouseEnter(list, { relatedTarget: trigger });
    fireEvent.wheel(list, { deltaY: 100 });
    expect(list).toBeVisible();
    fireEvent.mouseLeave(list, { relatedTarget: trigger });
    expect(list).toBeVisible();
    fireEvent.mouseLeave(trigger, { relatedTarget: document.body });
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.mouseEnter(trigger);
    const reopened = screen.getByRole("dialog", { name: "Ticket labels" });
    expect(trigger).toHaveAttribute("aria-controls", reopened.id);
    fireEvent.mouseLeave(trigger, { relatedTarget: reopened });
    fireEvent.mouseLeave(reopened, { relatedTarget: document.body });
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("ticket card relations", () => {
  it.each(["hover", "focus"])(
    "keeps related cards highlighted across card actions by %s",
    async (input) => {
      installLabelWidths();
      stubNetwork();
      const user = userEvent.setup();
      const ticket = {
        ...cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }),
        related_ids: ["related-ticket"],
        labels: [
          { key: "kind", value: "bug" },
          { key: "context", value: "Details" },
          { key: "note", value: "More details" },
        ],
      };
      render(
        <QueryClientProvider
          client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
        >
          <MemoryRouter>
            <CardStatusProvider projectId="project" enabled visible canEdit>
              <TicketCards
                tickets={[
                  ticket,
                  { ...cardWith(null), id: "related-ticket", title: "Related ticket" },
                ]}
                unread={[]}
                selectedTicketId={null}
                emptyLabel="No tickets"
              />
            </CardStatusProvider>
            <button type="button">Outside the card</button>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      const link = screen.getByRole("link", { name: ticket.title });
      const related = screen.getByRole("link", { name: "Related ticket" });
      const labels = screen.getByRole("button", { name: "+2 labels" });
      const wake = await screen.findByRole("button", { name: "Wake the Lead" });
      const outside = screen.getByRole("button", { name: "Outside the card" });
      const moveTo = async (target: HTMLElement) => {
        if (input === "hover") await user.hover(target);
        else act(() => target.focus());
        expect(related).toHaveAttribute("data-related-highlight", "true");
        expect(related.parentElement).toHaveClass("bg-muted/30");
      };
      await moveTo(link);
      await moveTo(labels);
      await moveTo(wake);
      if (input === "hover") await user.hover(outside);
      else act(() => outside.focus());
      expect(related).not.toHaveAttribute("data-related-highlight");
      expect(related.parentElement).not.toHaveClass("bg-muted/30");
    },
  );
});

describe("ticket card stall note", () => {
  it("shows the stall note and sends one Wake comment to the Lead", async () => {
    const comments = stubNetwork();
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }));
    expect(screen.getByText("Stalled · no one on this for 2h")).toBeInTheDocument();
    const card = screen.getByRole("link", { name: "Inbox filter by project" });
    expect(card).toHaveAccessibleDescription(/Stalled · no one on this for 2h/);
    expect(card).not.toHaveAccessibleDescription(/Wake|Retry/);
    // Wake waits for the router's name, so the comment mentions the role that exists.
    const wake = await screen.findByRole("button", { name: "Wake the Lead" });
    await waitFor(() => expect(wake).toBeEnabled());
    fireEvent.click(wake);
    fireEvent.click(wake);
    expect(await screen.findByText("Wake sent to the Lead")).toBeInTheDocument();
    expect(card).toHaveAccessibleDescription(/Stalled · no one on this for 2h/);
    expect(card).not.toHaveAccessibleDescription(/Wake sent/);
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
      expect(screen.getByTestId("factory-ticket-card")).toHaveAccessibleDescription(/Stalled/);
      // A minute after receipt the observation is expired: no note, no Wake, though the limit has passed.
      advance(46_000);
      expect(screen.queryByTestId("factory-card-stall")).toBeNull();
      expect(screen.queryByRole("button", { name: /Wake/ })).toBeNull();
      expect(screen.getByTestId("factory-ticket-card")).not.toHaveAccessibleDescription(/Stalled/);
      // A fresh read of the same idle ticket brings the note back.
      view.rerender(tree(observed(start + 61_000)));
      expect(screen.getByTestId("factory-card-stall")).toBeInTheDocument();
      expect(screen.getByTestId("factory-ticket-card")).toHaveAccessibleDescription(/Stalled/);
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
  expect(screen.getByTestId("factory-card-status-text")).toHaveTextContent(/^Approval needed$/);
});

/** The footer's screen-reader agent summary beside *stack*, not the card's other sr-only text. */
function agentsScreenReaderText(stack: HTMLElement) {
  return stack.parentElement!.parentElement!.querySelector(":scope > .sr-only");
}

describe("prompt wait label", () => {
  it("shows a prompt wait without adding requests", async () => {
    /** A server-reported prompt wait adds visible status using only the board snapshot. */
    const requests: string[] = [];
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      requests.push(String(input));
      return Response.json({ data: [] });
    });
    const baseline = renderCard(cardWith(null, ["idle"]));
    await act(async () => {});
    const before = requests.length;
    baseline.unmount();
    renderCard(cardWith(null, ["waiting on a prompt"]));
    await act(async () => {});
    expect(screen.getByText("Waiting on a prompt", { exact: true })).toBeVisible();
    expect(screen.getByRole("link", { name: "Inbox filter by project" })).toHaveAttribute(
      "title",
      "Session activity unknown\nWaiting on a prompt\nAgents (1): Worker 0",
    );
    expect(screen.getByTestId("factory-card-activity")).toHaveAttribute("data-activity", "unknown");
    expect(requests).toHaveLength(before);
    expect(requests).toEqual([]);
  });

  it.each(["waiting for approval", "idle", "archived", "running", "unknown"])(
    "removes the prompt wait when the server reports %s",
    (state) => {
      /** Only the exact prompt-wait state earns the label, regardless of last update age. */
      const waiting = renderCard(cardWith(null, ["waiting on a prompt"]));
      expect(screen.getByText("Waiting on a prompt", { exact: true })).toBeVisible();
      waiting.unmount();
      const ticket = cardWith(null, [state]);
      ticket.card_status!.agents![0].last_update = nowSeconds() - 60 * 60;
      renderCard(ticket);
      expect(screen.queryByText("Waiting on a prompt", { exact: true })).toBeNull();
      expect(
        screen.getByRole("link", { name: "Inbox filter by project" }),
      ).not.toHaveAccessibleDescription(/waiting on a prompt/i);
    },
  );

  it("keeps the prompt wait when the board snapshot is stale", () => {
    /** Non-running agent states survive stale board reads until the server replaces them. */
    const ticket = cardWith(null, ["waiting on a prompt"]);
    ticket.card_status!.observed_at = nowSeconds() - 60 * 60;
    ticket.card_status!.receivedAt = Date.now() - 60_000;
    renderCard(ticket);
    expect(screen.getByText("Waiting on a prompt", { exact: true })).toBeVisible();
    expect(
      screen.getByRole("link", { name: "Inbox filter by project" }),
    ).toHaveAccessibleDescription(/Waiting on a prompt/);
    expect(screen.getByTestId("factory-card-activity")).toHaveAccessibleName(
      "Session activity unknown",
    );
  });

  it("describes multiple prompt waits once to screen readers", () => {
    /** The aggregate visible label replaces duplicate per-agent prompt-wait announcements. */
    renderCard(cardWith(null, ["waiting on a prompt", "waiting on a prompt", "idle"]));
    expect(screen.getAllByText("Waiting on a prompt", { exact: true })).toHaveLength(1);
    const link = screen.getByRole("link", { name: "Inbox filter by project" });
    const description = link
      .getAttribute("aria-describedby")!
      .split(" ")
      .map((id) => document.getElementById(id)!.textContent)
      .join(" ");
    expect(description.match(/waiting on a prompt/gi)).toHaveLength(1);
    const summary = agentsScreenReaderText(screen.getByTestId("factory-card-agents"));
    expect(summary).not.toHaveTextContent(/waiting on a prompt/i);
    expect(summary).toHaveTextContent("3 agents.");
    expect(summary).toHaveTextContent("Worker 0.");
    expect(summary).toHaveTextContent("Worker 1.");
    expect(summary).toHaveTextContent("Worker 2: idle");
  });

  it.each(["question", "risk-ok"])("defers to a raised %s ask", (reason) => {
    /** A raised question or approval already supplies the card's visible response cue. */
    const ticket = cardWith(null, ["waiting on a prompt"]);
    const waiting = renderCard(ticket);
    expect(screen.getByText("Waiting on a prompt", { exact: true })).toBeVisible();
    waiting.unmount();
    ticket.ask = { reason, question: "Which layout?", responders: [] };
    renderCard(ticket);
    expect(screen.queryByText("Waiting on a prompt", { exact: true })).toBeNull();
    expect(screen.getByTestId("factory-card-waiting")).toBeVisible();
    expect(screen.getByTestId("factory-card-waiting")).toHaveTextContent(
      reason === "question" ? "Response needed" : "Approval needed",
    );
    expect(screen.queryByTestId("factory-card-status")).toBeNull();
  });

  it.each(["person", "sign_off", "until"] as const)(
    "respects a %s ticket wait alongside a prompt wait",
    (kind) => {
      /** Person waits cover the same response cue; approval and timed waits stay distinct. */
      const ticket = cardWith(null, ["waiting on a prompt"]);
      const waiting = renderCard(ticket);
      expect(screen.getByText("Waiting on a prompt", { exact: true })).toBeVisible();
      waiting.unmount();
      ticket.card_status!.wait = {
        kind,
        reason: "risk-ok",
        responders: [],
        raised_at: nowSeconds(),
        until: nowSeconds() + 3600,
      };
      renderCard(ticket);
      expect(screen.getByTestId("factory-card-status-text")).toBeVisible();
      const prompt = screen.queryByText("Waiting on a prompt", { exact: true });
      if (kind === "person") {
        expect(prompt).toBeNull();
        expect(screen.getByTestId("factory-card-status-text")).toHaveTextContent("Response needed");
      } else {
        expect(prompt).toBeVisible();
        expect(screen.getByTestId("factory-card-status-text")).toHaveTextContent(
          kind === "sign_off" ? "Waiting on risk approval" : "Waiting until",
        );
        expect(
          screen.getByRole("link", { name: "Inbox filter by project" }),
        ).toHaveAccessibleDescription(/Waiting on a prompt/);
      }
    },
  );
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
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    renderCard(ticket);
    const stack = screen.getByTestId("factory-card-agents");
    expect(within(stack).getByTestId("factory-session-placeholder")).toHaveClass("bg-card-solid");
    expect(stack.querySelector(".lucide-bot")).not.toBeNull();
    expect(fetch).not.toHaveBeenCalled();
    expect(within(stack).queryByTestId("factory-card-agents-more")).toBeNull();
    expect(screen.queryByText(/^1 agent$/)).toBeNull();
    expect(agentsScreenReaderText(stack)).toHaveTextContent("1 agent.");
    // The card's hover summary and the stack's tooltip carry the count; hidden sessions stay unnamed.
    const agentsText = redacted === false ? "Agents (1): Untitled session" : "Agents (1)";
    expect(screen.getByRole("link", { name: "Inbox filter by project" })).toHaveAttribute(
      "title",
      `Session activity unknown\n${agentsText}`,
    );
    await userEvent.setup().hover(stack.parentElement!);
    expect((await screen.findByRole("tooltip")).textContent).toBe(agentsText);
  },
);

it.each([
  { visibility: "readable", name: "Example worker", redacted: false, icon: true },
  { visibility: "hidden", name: null, redacted: true, icon: false },
])(
  "uses a $visibility roleless session's cached harness only when the card names it",
  ({ name, redacted, icon }) => {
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
          name,
          identity_id: null,
          redacted,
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
    expect(avatar.querySelector('[data-harness-icon="codex"]') !== null).toBe(icon);
    expect(avatar.querySelector(".lucide-bot") !== null).toBe(!icon);
    expect(view.container).not.toHaveTextContent("Private worker title");
    expect(screen.queryByTitle("Codex")).toBeNull();
    expect(fetch).not.toHaveBeenCalled();
  },
);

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
    renderCard(ticket);
    const stack = screen.getByTestId("factory-card-agents");
    expect(within(stack).getAllByTestId("factory-session-placeholder")).toHaveLength(1);
    expect(stack.querySelector(".lucide-bot")).not.toBeNull();
    expect(within(stack).getByTestId("factory-card-agents-more")).toHaveTextContent(overflow);
    expect(screen.queryByText(`${total}${capped ? "+" : ""} agents`)).toBeNull();
    expect(agentsScreenReaderText(stack)).toHaveTextContent(`${total}${capped ? "+" : ""} agents.`);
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
  const link = screen.getByRole("link", { name: ticket.title });
  expect(link).toHaveAttribute("title", expect.stringContaining("Claude Code"));
  expect(link.getAttribute("title")).not.toContain("claude-native-ui");
  // The native hover summary names the session once in activity and once in the agent list.
  expect(link.getAttribute("title")?.match(/Claude Code/g)).toHaveLength(2);
  await userEvent.setup().hover(screen.getByTestId("factory-card-agents").parentElement!);
  expect(await screen.findByRole("tooltip")).toHaveTextContent(/^Agents \(1\): Claude Code$/);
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
        <TicketCardAgents status={status} activityMark={activityMark} />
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
