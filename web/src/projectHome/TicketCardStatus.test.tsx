import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as identity from "@/lib/identity";
import * as api from "@/lib/projectTicketsApi";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { workingFor } from "./ProjectTicketBoard";
import { cardMark, cardStatus, cardWait, TicketCardMark } from "./TicketCardStatus";
import { ticketStalled } from "./ticketStall";

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ project_tickets: true, project_ticket_stages: true }),
}));
const projects = vi.hoisted(() => ({ router: { identity_id: "orchestrator", name: "Lead" } }));
vi.mock("./useProjectAgentSession", () => ({
  useProjectRecord: () => ({ data: { id: "project", name: "Shipping", router: projects.router } }),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof identity>()),
  getCurrentUserId: () => "viewer@example.com",
}));
vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  commentOnTicket: vi.fn(),
}));

const NOW_MS = 1_800_000_000_000;
const TWO_HOURS_AGO = NOW_MS / 1000 - 2 * 3600;

const ticket = {
  id: "stuck",
  project_id: "project",
  title: "Inbox filter by project",
  stall: { idle_since: TWO_HOURS_AGO, after_s: 2 * 3600 },
} as ProjectTicket;

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  projects.router = { identity_id: "orchestrator", name: "Lead" };
});

function renderFooter(card: ProjectTicket) {
  const view = renderStatus(card);
  const icon = screen.queryByTestId("ticket-stalled");
  if (icon) fireEvent.mouseEnter(icon);
  return view;
}

function renderStatus(card: ProjectTicket) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <TicketCardMark ticket={card} nowMs={NOW_MS} />
    </QueryClientProvider>,
  );
}

describe("stalled cards", () => {
  it("read as stalled only once the stage's threshold passes", () => {
    expect(ticketStalled(ticket, NOW_MS)).toBe(true);
    expect(ticketStalled(ticket, NOW_MS - 1000)).toBe(false);
    expect(ticketStalled({ stall: null }, NOW_MS)).toBe(false);
  });

  it("explain the stall and wake the Lead with an @Lead comment", async () => {
    vi.mocked(api.commentOnTicket).mockResolvedValue(ticket);
    renderFooter(ticket);
    expect(screen.getByTestId("ticket-stalled")).toHaveAttribute(
      "aria-label",
      "Stalled · no one on this for 2h",
    );
    expect(screen.getByTestId("ticket-status-popover").textContent).toContain(
      "nothing has changed for 2h",
    );
    fireEvent.click(screen.getByRole("button", { name: "Wake the Lead" }));
    await waitFor(() =>
      expect(api.commentOnTicket).toHaveBeenCalledWith("project", "stuck", {
        text: "@Lead this ticket has had no one on it for 2h. Please find out why and get it moving.",
        kind: "comment",
      }),
    );
  });

  it("wake the project's own router when the owner chose another persona", async () => {
    projects.router = { identity_id: "pm", name: "Product Manager" };
    vi.mocked(api.commentOnTicket).mockResolvedValue(ticket);
    renderFooter(ticket);
    fireEvent.click(screen.getByRole("button", { name: "Wake Product Manager" }));
    await waitFor(() =>
      expect(api.commentOnTicket).toHaveBeenCalledWith("project", "stuck", {
        text: "@Product Manager this ticket has had no one on it for 2h. Please find out why and get it moving.",
        kind: "comment",
      }),
    );
  });

  it("show nothing before the threshold", () => {
    renderFooter({ ...ticket, stall: { idle_since: TWO_HOURS_AGO + 60, after_s: 2 * 3600 } });
    expect(screen.queryByTestId("ticket-stalled")).toBeNull();
  });

  it("say what waiting work waits on, and mark the waits a person must act on", async () => {
    const waiting = (wait: ProjectTicket["wait"], extra: Partial<ProjectTicket> = {}) =>
      cardStatus({ ...ticket, ...extra, stall: null, wait }, NOW_MS, "viewer@example.com");
    // A sign-off is a person's action: it asks for attention, but it isn't stuck.
    expect(waiting({ kind: "sign_off", on: ["risk-ok"] })).toMatchObject({
      kind: "attention",
      label: "Waiting on risk-ok",
      icon: "sign_off",
    });
    expect(waiting({ kind: "land", on: [] })).toMatchObject({
      kind: "waiting",
      label: "Waiting to land",
      icon: "time",
    });
    const askOf = (responder: string) => ({
      labels: [{ key: "needs-human", value: "Which countries?" }],
      waiting_on: { reason: "ask", responders: [responder], raised_by_user_id: null },
    });
    // The card's hand already says it needs the viewer.
    expect(waiting({ kind: "person", on: [] }, askOf("viewer@example.com"))).toBeNull();
    // Answered with an edit that kept the label: the wait remains, but no one is asked.
    const answered = { labels: askOf("ann.lee@example.com").labels, waiting_on: null };
    expect(waiting({ kind: "person", on: [] }, answered)).toBeNull();
    expect(waiting({ kind: "person", on: [] }, askOf("ann.lee@example.com"))).toMatchObject({
      kind: "attention",
      label: "Waiting on Ann Lee",
      icon: "question",
    });
    // A ticket outside a working stage has no wait, but its open ask still waits on Ann.
    expect(waiting(null, askOf("ann.lee@example.com"))).toMatchObject({ kind: "attention" });
    expect(waiting(null, askOf("viewer@example.com"))).toBeNull();
    expect(waiting({ kind: "until", on: ["2026-11-27T10:00Z release is out"] })).toMatchObject({
      kind: "waiting",
      detail: "release is out",
    });
    const signOff = {
      ...ticket,
      stall: null,
      wait: { kind: "sign_off" as const, on: ["product-ok"] },
    };
    renderStatus(signOff);
    expect(screen.queryByTestId("ticket-stalled")).toBeNull();
    const mark = screen.getByTestId("ticket-waiting-on-person");
    expect(mark).toHaveAccessibleName("Waiting on product-ok");
    // Focus opens the same panel as hover, saying why.
    fireEvent.focus(mark);
    expect((await screen.findByTestId("ticket-status-popover")).textContent).toContain(
      "it lands once a person adds the sign-off",
    );
  });

  it("show one mark: needs you, else blocked, else stuck; an expected wait shows none", async () => {
    const threeDaysAgo = NOW_MS / 1000 - 3 * 24 * 3600;
    const mark = (extra: Partial<ProjectTicket>) =>
      cardMark({ ...ticket, stall: null, wait: null, ...extra }, NOW_MS, "viewer@example.com");
    const askOf = (responder: string) => ({
      labels: [{ key: "needs-human", value: "Which countries?" }],
      waiting_on: { reason: "ask", responders: [responder], raised_by_user_id: null },
    });
    const longPerson = { kind: "person" as const, on: [], since: threeDaysAgo, after_s: 48 * 3600 };
    // An ask of the viewer is the hand, even once it ran long: waking the Lead won't answer it.
    expect(mark({ ...askOf("viewer@example.com"), wait: longPerson })).toMatchObject({
      kind: "you",
      stuck: null,
    });
    expect(
      mark({ ...askOf("ann.lee@example.com"), wait: { kind: "person", on: [] } }),
    ).toMatchObject({
      kind: "blocked",
      icon: "question",
      label: "Waiting on Ann Lee",
      stuck: null,
    });
    // Blocked and stuck: the bubble, carrying Wake the Lead.
    expect(mark({ ...askOf("ann.lee@example.com"), wait: longPerson })).toMatchObject({
      kind: "blocked",
      icon: "question",
      stuck: { kind: "long_wait", label: "Waiting on Ann Lee · for 3d" },
    });
    expect(mark({ stall: { idle_since: TWO_HOURS_AGO, after_s: 3600 } })).toMatchObject({
      kind: "stuck",
      icon: "hourglass",
    });
    // A set time or the landing queue needs no one: no mark.
    expect(mark({ wait: { kind: "until", on: ["2026-11-27T10:00Z release"] } })).toBeNull();
    expect(mark({ wait: { kind: "land", on: [] } })).toBeNull();

    vi.mocked(api.commentOnTicket).mockResolvedValue(ticket);
    renderStatus({ ...ticket, ...askOf("ann.lee@example.com"), stall: null, wait: longPerson });
    const bubble = screen.getByTestId("ticket-waiting-on-person");
    // Focus shows the panel; Enter (a click) then moves into it, to Wake the Lead.
    fireEvent.focus(bubble);
    const wake = await screen.findByRole("button", { name: "Wake the Lead" });
    fireEvent.click(bubble);
    expect(wake).toHaveFocus();
    expect(screen.getByTestId("ticket-status-popover")).toBeInTheDocument();
    // One Escape closes it, back on the mark; waiting lets the returned focus try to reopen it.
    fireEvent.keyDown(wake, { key: "Escape" });
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(screen.queryByTestId("ticket-status-popover")).toBeNull();
    expect(bubble).toHaveFocus();
    // Tabbing away and back still opens it.
    fireEvent.blur(bubble);
    fireEvent.focus(bubble);
    expect(await screen.findByTestId("ticket-status-popover")).toBeInTheDocument();
    fireEvent.click(bubble);
    fireEvent.click(await screen.findByRole("button", { name: "Wake the Lead" }));
    await waitFor(() =>
      expect(api.commentOnTicket).toHaveBeenCalledWith("project", "stuck", {
        text: "@Lead this ticket has been waiting on Ann Lee for 3d. Please find out why and get it moving.",
        kind: "comment",
      }),
    );
  });

  it("leave focus where it was when the pointer only passes over a mark", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <button type="button">Comment box</button>
        <TicketCardMark ticket={ticket} nowMs={NOW_MS} />
      </QueryClientProvider>,
    );
    const elsewhere = screen.getByRole("button", { name: "Comment box" });
    elsewhere.focus();
    const mark = screen.getByTestId("ticket-stalled");
    fireEvent.mouseEnter(mark);
    expect(await screen.findByTestId("ticket-status-popover")).toBeInTheDocument();
    fireEvent.mouseLeave(mark);
    // Past the hover close delay and the panel's own focus hand-back.
    await new Promise((resolve) => {
      setTimeout(resolve, 300);
    });
    expect(screen.queryByTestId("ticket-status-popover")).toBeNull();
    expect(elsewhere).toHaveFocus();
  });

  // Radix hands no focus back after a right or middle click outside; nothing in the diff shows that.
  it("open on the next focus after a right click elsewhere closed the panel", async () => {
    renderStatus(ticket);
    const mark = screen.getByTestId("ticket-stalled");
    fireEvent.focus(mark);
    const wake = await screen.findByRole("button", { name: "Wake the Lead" });
    fireEvent.click(mark);
    expect(wake).toHaveFocus();
    const settle = () =>
      new Promise((resolve) => {
        setTimeout(resolve, 50);
      });
    await settle();
    fireEvent.pointerDown(document.body, { button: 2 });
    await settle();
    expect(screen.queryByTestId("ticket-status-popover")).toBeNull();
    fireEvent.focus(mark);
    expect(await screen.findByTestId("ticket-status-popover")).toBeInTheDocument();
  });

  it("flag a wait that ran too long, count it as stuck and offer Wake", async () => {
    const threeDaysAgo = NOW_MS / 1000 - 3 * 24 * 3600;
    const long = {
      ...ticket,
      stall: null,
      wait: { kind: "land" as const, on: [], since: threeDaysAgo, after_s: 24 * 3600 },
    };
    expect(ticketStalled(long, NOW_MS)).toBe(true);
    expect(ticketStalled({ ...long, wait: { ...long.wait, after_s: null } }, NOW_MS)).toBe(false);
    expect(
      cardStatus(
        { ...long, wait: { kind: "person", on: [], since: threeDaysAgo, after_s: 48 * 3600 } },
        NOW_MS,
        "viewer@example.com",
      ),
    ).toMatchObject({ kind: "long_wait", label: "Waiting on a person · for 3d" });
    // The footer flags it as stuck, and the mark after the number still says what it waits on.
    expect(cardWait(long, NOW_MS, "viewer@example.com")).toMatchObject({
      kind: "waiting",
      label: "Waiting to land",
    });
    vi.mocked(api.commentOnTicket).mockResolvedValue(ticket);
    renderFooter(long);
    expect(screen.getByTestId("ticket-stalled")).toHaveAttribute(
      "aria-label",
      "Waiting to land · for 3d",
    );
    expect(screen.getByTestId("ticket-status-popover").textContent).toContain(
      "Nothing has moved for 3d",
    );
    fireEvent.click(screen.getByRole("button", { name: "Wake the Lead" }));
    await waitFor(() =>
      expect(api.commentOnTicket).toHaveBeenCalledWith("project", "stuck", {
        text: "@Lead this ticket has been waiting to land for 3d. Please find out why and get it moving.",
        kind: "comment",
      }),
    );
  });

  it("say how long a worker has been at it", () => {
    expect(workingFor(30)).toBe("");
    expect(workingFor(12 * 60 + 5)).toBe("12m");
    expect(workingFor(65 * 60)).toBe("1h 5m");
  });
});
