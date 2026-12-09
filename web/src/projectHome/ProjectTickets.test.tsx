import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectTicketBoard } from "./ProjectTicketBoard";
import { usePhoneLaneStore } from "./phoneLaneStore";
import { ProjectOrchestratorPanel, ProjectTicketPanel } from "./ProjectTicketPanel";
import { TicketCommentBody } from "./TicketCommentBody";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { writeSubmitWithModEnter } from "@/lib/composerSendShortcutPreferences";
import { useIsPhoneViewport } from "@/hooks/useIsPhoneViewport";
import { fetchConversationById } from "@/hooks/useOpenSessionRow";
import { conversation } from "@/test/sidebarMockHelpers";
import type { ProjectTicket, TicketChanges, TicketEvent } from "@/lib/projectTicketsApi";
import type { ProjectIdentity } from "@/lib/projectsApi";
import * as api from "@/lib/projectTicketsApi";
import * as projectsApi from "@/lib/projectsApi";
import { getSessionSlim } from "@/lib/sessionsApi";
import type * as SessionsModule from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { useLocation, useParams, useSearchParams } from "@/lib/routing";
import { buildMessageDeepLink } from "@/lib/messageDeepLink";
import { ProjectTicketUpdates } from "./ProjectTicketUpdates";
import { ticketSelectionIds } from "./projectHomeNavigation";

const capabilities = vi.hoisted(() => ({
  lifecycle: true,
  involvement: true,
  stages: true,
  eventsBefore: true,
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({
    project_tickets: true,
    project_ticket_lifecycle: capabilities.lifecycle,
    project_ticket_agent_involvement: capabilities.involvement,
    project_ticket_stages: capabilities.stages,
    project_ticket_events_before: capabilities.eventsBefore,
  }),
}));

vi.mock("@/hooks/useConversations", () => ({
  useAutomationsEnabled: () => false,
  useProjects: () => ({
    data: [{ id: "project", name: "Shipping" }],
    isLoading: false,
    error: null,
  }),
}));
vi.mock("@/shell/NewChatDialog", () => ({
  NewChatLandingScreen: () => <output aria-label="Orchestrator composer" />,
}));
vi.mock("@/hooks/useOpenSessionRow", () => ({ fetchConversationById: vi.fn() }));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: vi.fn(() => false) }));
vi.mock("@/hooks/useIsPhoneViewport", () => ({ useIsPhoneViewport: vi.fn(() => false) }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "local" }));
vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  listTickets: vi.fn(),
  getTicket: vi.fn(),
  createTicket: vi.fn(),
  updateTicket: vi.fn(),
  listTicketEvents: vi.fn(),
  listTicketSessions: vi.fn(),
  commentOnTicket: vi.fn(),
  listRelatedTickets: vi.fn(),
  linkRelatedTicket: vi.fn(),
  setTicketSessionInvolvement: vi.fn(),
  setTicketOwner: vi.fn(),
  getTicketStages: vi.fn(),
  getProjectFile: vi.fn(),
  listProjectLibrary: vi.fn(),
  saveProjectLink: vi.fn(),
  addTicketOutputs: vi.fn(),
}));
vi.mock("@/lib/projectsApi", () => ({
  getProject: vi.fn(),
  createProject: vi.fn(),
  listProjectIdentities: vi.fn(),
  listProjectShares: vi.fn(),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsModule>()),
  getSessionSlim: vi.fn(),
}));

let ticket: ProjectTicket;
const clients: QueryClient[] = [];
function LocationProbe() {
  return <output aria-label="Current location">{useLocation().search}</output>;
}

function SessionRoute() {
  return <output aria-label="Existing session chat">{useParams().sessionId}</output>;
}

function renderBoard(element: React.ReactNode, entry = "/") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  clients.push(client);
  const rendered = render(element, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[entry]}>
            <Routes>
              <Route path="/c/:sessionId" element={<SessionRoute />} />
              <Route path="*" element={children} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>
    ),
  });
  return { ...rendered, client };
}

function TicketBatchFlow({ ids }: { ids: string[] }) {
  const [search] = useSearchParams();
  return search.get("view") === "board" ? (
    <ProjectTicketBoard
      projectName="Shipping"
      selectedTicketId={null}
      ticketIds={ticketSelectionIds(search)}
    />
  ) : (
    <ProjectTicketUpdates
      projectId="project"
      batch={{ bubbleId: "response", ticketIds: ids, kind: "created" }}
    />
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  capabilities.lifecycle = true;
  capabilities.involvement = true;
  capabilities.stages = true;
  capabilities.eventsBefore = true;
  vi.mocked(api.getTicketStages).mockResolvedValue(structuredClone(api.DEFAULT_TICKET_STAGES));
  vi.mocked(useIsMobileViewport).mockReturnValue(false);
  vi.mocked(useIsPhoneViewport).mockReturnValue(false);
  usePhoneLaneStore.setState({ lanes: {} });
  vi.mocked(fetchConversationById).mockImplementation(async (id) =>
    id === "orchestrator"
      ? conversation(id, { title: "Main", agent_name: "maestro", harness: "claude-sdk" })
      : null,
  );
  vi.mocked(projectsApi.getProject).mockResolvedValue({
    id: "project",
    name: "Shipping",
    main_session_id: "orchestrator",
    main_session_state: "active",
  });
  vi.mocked(projectsApi.listProjectIdentities).mockResolvedValue([]);
  vi.mocked(projectsApi.listProjectShares).mockResolvedValue({ owner_user_id: "local", data: [] });
  vi.mocked(getSessionSlim).mockImplementation(
    async (id) =>
      ({
        id,
        projectId: "project",
        archived: false,
      }) as Session,
  );
  ticket = {
    id: "ticket",
    project_id: "project",
    title: "Ship the board",
    description: "",
    stage_id: "open",
    labels: [{ key: "needs-human", value: "approval" }],
    latest_update: "Created the ticket",
    comment_count: 0,
    created_at: 1000,
    updated_at: 1000,
  };
  vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
    data: options?.stage_id === ticket.stage_id ? [ticket] : [],
    has_more: false,
    last_id: ticket.id,
  }));
  vi.mocked(api.getTicket).mockImplementation(async () => ticket);
  vi.mocked(api.createTicket).mockImplementation(async (_id, body) => ({ ...ticket, ...body }));
  vi.mocked(api.updateTicket).mockImplementation(
    async (_projectId, _id, changes: TicketChanges) => {
      const { comment: _comment, add_labels, remove_labels, ...fields } = changes;
      ticket = { ...ticket, ...fields };
      if (add_labels || remove_labels) {
        // Like the server: apply adds and removes to the labels as they are now.
        const removed = new Set(remove_labels ?? []);
        const added = new Map((add_labels ?? []).map((label) => [label.key, label]));
        const kept = ticket.labels
          .filter((label) => !removed.has(label.key))
          .map((label) => added.get(label.key) ?? label);
        const fresh = [...added.values()].filter(
          (label) => !ticket.labels.some((existing) => existing.key === label.key),
        );
        ticket = { ...ticket, labels: [...kept, ...fresh] };
      }
      return ticket;
    },
  );
  vi.mocked(api.commentOnTicket).mockResolvedValue(ticket);
  vi.mocked(api.listTicketEvents).mockResolvedValue({
    data: [],
    has_more: false,
    last_position: -1,
  });
  vi.mocked(api.listTicketSessions).mockResolvedValue({ data: [], has_more: false, last_id: null });
  vi.mocked(api.listRelatedTickets).mockResolvedValue({ data: [], has_more: false, last_id: null });
  vi.mocked(api.linkRelatedTicket).mockResolvedValue(ticket);
  vi.mocked(api.setTicketSessionInvolvement).mockResolvedValue(ticket);
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  // Unsent ticket comments and new-ticket forms persist as drafts.
  window.localStorage.clear();
});

describe("ticket updates in Chat", () => {
  it("shows three current records, refreshes their stages, and drops inaccessible row details", async () => {
    vi.mocked(api.getTicket).mockImplementation(async (_project, id) => ({
      ...ticket,
      id,
      title: `Ticket ${id}`,
    }));
    const { client } = renderBoard(
      <ProjectTicketUpdates
        projectId="project"
        batch={{
          bubbleId: "response",
          kind: "updated",
          ticketIds: ["one", "two", "three", "four"],
        }}
      />,
    );
    expect(await screen.findByText("Ticket one")).toBeVisible();
    expect(screen.getAllByRole("listitem")).toHaveLength(3);
    expect(screen.getByRole("link", { name: "View all 4" })).toHaveAttribute(
      "href",
      "/?view=board&tickets=one%2Ctwo%2Cthree%2Cfour",
    );
    expect(vi.mocked(api.getTicket).mock.calls.map((call) => call[1])).toEqual([
      "one",
      "two",
      "three",
    ]);
    act(() =>
      client.setQueryData(["project-tickets", "project", "one"], {
        ...ticket,
        id: "one",
        title: "Current title",
        stage_id: "done",
      }),
    );
    expect(await screen.findByText("Current title")).toBeVisible();
    expect(screen.getByText("Done")).toBeVisible();
    vi.mocked(api.getTicket).mockRejectedValue(new Error("Ticket unavailable"));
    await act(() =>
      client.invalidateQueries({ queryKey: ["project-tickets", "project", "one"], exact: true }),
    );
    expect(await screen.findByText("Ticket unavailable")).toBeVisible();
    expect(screen.queryByText("Current title")).toBeNull();
  });

  it("opens a large explicit batch without scanning Board and pages requests before clearing the filter", async () => {
    const ids = Array.from({ length: 30 }, (_, index) => `ticket-${index}`);
    vi.mocked(api.getTicket).mockImplementation(async (_project, id) => ({
      ...ticket,
      id,
      title: `Ticket ${id}`,
    }));
    renderBoard(<TicketBatchFlow ids={ids} />);
    fireEvent.click(screen.getByRole("link", { name: "View all 30" }));
    expect(await screen.findByText("Ticket ticket-24")).toBeVisible();
    expect(screen.queryByText("Ticket ticket-25")).toBeNull();
    expect(new Set(vi.mocked(api.getTicket).mock.calls.map((call) => call[1])).size).toBe(25);
    expect(api.listTickets).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Ticket ticket-29")).toBeVisible();
    fireEvent.click(screen.getByRole("link", { name: "Clear ticket filter" }));
    expect(await screen.findByText("Ship the board")).toBeVisible();
    expect(api.listTickets).toHaveBeenCalled();
    expect(screen.queryByRole("link", { name: "Clear ticket filter" })).toBeNull();
  });

  it("drops the panel's own bar on a phone page, keeping Copy URL for the top bar", async () => {
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
        expanded
        phonePage
      />,
    );
    expect(await screen.findByLabelText("Add a comment")).toBeInTheDocument();
    // The top bar's Back replaces Close; its controls slot takes Copy URL.
    expect(screen.queryByRole("button", { name: "Close panel" })).toBeNull();
    expect(screen.getByTestId("ticket-copy-link")).toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 2, name: "Ship the board" })).toHaveClass(
      "sr-only",
    );
  });

  it("opens Maestro directly in the normal session view", async () => {
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    fireEvent.change(await screen.findByLabelText("Add a comment"), {
      target: { value: "Keep this ticket draft" },
    });
    expect(screen.queryByText("Ask in Chat")).toBeNull();
    fireEvent.click(await screen.findByRole("link", { name: "Open chat with: Lead" }));
    expect(await screen.findByLabelText("Existing session chat")).toHaveTextContent("orchestrator");
    expect(projectsApi.createProject).not.toHaveBeenCalled();
    expect(screen.queryByRole("link", { name: "Back to ticket" })).toBeNull();
    expect(api.commentOnTicket).not.toHaveBeenCalled();
  });
});

describe("Ticket comment previews", () => {
  const messageUrl = buildMessageDeepLink("response:part/2", "https://app.example/c/worker");
  const diagnostics = "Diagnostic record. ".repeat(80);

  it("keeps whole Markdown blocks and exact-message links, with keyboard access to the full comment", async () => {
    const user = userEvent.setup();
    renderBoard(
      <TicketCommentBody
        body={[
          "**Outcome**",
          "",
          "Built the requested change.",
          "",
          "**Evidence**",
          "",
          `[Full verification](${messageUrl})`,
          "",
          "**Details**",
          "",
          diagnostics,
          "",
          "Pending owner confirmation.",
        ].join("\n")}
      />,
    );
    expect(screen.getByText("Outcome")).toHaveAttribute("data-streamdown", "strong");
    expect(screen.getByText("Evidence")).toHaveAttribute("data-streamdown", "strong");
    expect(screen.getByRole("link", { name: "Full verification" })).toHaveAttribute(
      "href",
      messageUrl,
    );
    expect(screen.queryByText("Details")).toBeNull();
    expect(screen.queryByText("Pending owner confirmation.")).toBeNull();
    expect(screen.queryByText("Preview")).toBeNull();
    const toggle = screen.getByRole("button", { name: "Show more" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(document.getElementById(toggle.getAttribute("aria-controls")!)).toBeInTheDocument();
    toggle.focus();
    await user.keyboard("{Enter}");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveFocus();
    expect(screen.getByText("Pending owner confirmation.")).toBeInTheDocument();
    expect(screen.getByText("Details")).toHaveAttribute("data-streamdown", "strong");
    expect(screen.getByText(diagnostics.trim())).toBeInTheDocument();
    expect(screen.queryByText("Preview")).toBeNull();
    expect(toggle).toHaveAccessibleName("Show less");
    await user.keyboard(" ");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveFocus();
    expect(screen.queryByText("Pending owner confirmation.")).toBeNull();
    expect(screen.getByRole("link", { name: "Full verification" })).toHaveAttribute(
      "href",
      messageUrl,
    );
  });

  it.each([
    ["one oversized paragraph", `**Outcome:** ${diagnostics}[Full verification](${messageUrl})`],
    ["a fenced block", `\`\`\`text\n${diagnostics}\n\`\`\`\n\n[Full verification](${messageUrl})`],
    [
      "reference definitions",
      `[Full verification][source]\n\n${diagnostics}\n\n[source]: ${messageUrl}`,
    ],
    [
      "a label before a large block",
      `**Evidence**\n\n${diagnostics}\n\n[Full verification](${messageUrl})`,
    ],
  ])(
    "uses a bounded plain preview for %s without damaging the full Markdown",
    async (_label, body) => {
      const user = userEvent.setup();
      renderBoard(<TicketCommentBody body={body} />);
      const toggle = screen.getByRole("button", { name: "Show more" });
      const content = document.getElementById(toggle.getAttribute("aria-controls")!)!;
      expect(content.textContent!.length).toBeLessThanOrEqual(601);
      expect(content).toHaveTextContent("Diagnostic record.");
      expect(content).not.toHaveTextContent("```");
      expect(content).not.toHaveTextContent("**Outcome:**");
      expect(screen.queryByRole("link")).toBeNull();
      await user.click(toggle);
      expect(screen.getByRole("link", { name: "Full verification" })).toHaveAttribute(
        "href",
        messageUrl,
      );
      expect(content).toHaveTextContent(diagnostics.trim());
    },
  );

  it("bounds tall comments without cutting Markdown list items", async () => {
    const user = userEvent.setup();
    const body = Array.from({ length: 16 }, (_, index) => `- Check ${index + 1}`).join("\n");
    renderBoard(<TicketCommentBody body={body} />);
    expect(screen.queryByRole("list")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Show more" }));
    expect(screen.getAllByRole("listitem")).toHaveLength(16);
    expect(screen.getByText("Check 16")).toBeInTheDocument();
  });
});

describe("Project ticket board", () => {
  it("keeps a phone's picked lane when the reader comes back to the board", async () => {
    vi.mocked(useIsMobileViewport).mockReturnValue(true);
    vi.mocked(useIsPhoneViewport).mockReturnValue(true);
    const first = renderBoard(
      <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />,
    );
    const done = await screen.findByTestId("ticket-lane-tab-done");
    await userEvent.click(done);
    expect(done).toHaveAttribute("data-state", "active");
    // Leaving for a session unmounts the board; coming back mounts a new one.
    first.unmount();
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    expect(await screen.findByTestId("ticket-lane-tab-done")).toHaveAttribute(
      "data-state",
      "active",
    );
  });

  it("overlays deduplicated agent icons as one stack without changing ticket navigation", async () => {
    ticket.agents = [
      { agent_name: "claude-native-ui", harness: "claude-native" },
      { agent_name: "claude-native-ui (fork one)", harness: "claude-native" },
      { agent_name: "claude-native", harness: "claude-native" },
      { agent_name: "maestro", harness: "codex" },
      { agent_name: "codex-native-ui", harness: "codex-native" },
      { agent_name: "debby", harness: "claude-sdk" },
    ];
    ticket.comment_count = 3;
    const user = userEvent.setup();
    renderBoard(
      <>
        <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />
        <LocationProbe />
      </>,
    );
    const stack = await screen.findByTestId("ticket-agents");
    expect(stack).toHaveAccessibleName(/^Involved: Claude Code, Maestro, /);
    expect(stack.closest("a")).toBeNull();
    // Four agents: two icons and a +2, none of them a control of its own.
    expect(stack.children).toHaveLength(3);
    expect(stack.lastElementChild).toHaveTextContent(/^\+2$/);
    expect(within(stack).queryAllByRole("button")).toHaveLength(0);
    expect(stack.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
    expect(stack.querySelector('[data-agent-icon="maestro"]')).not.toBeNull();
    // The comment count ends the footer; the stack's room sits just before it.
    const card = screen.getByRole("link", { name: "Open ticket: Ship the board" });
    const count = within(card).getByLabelText("3 comments");
    expect(count.parentElement?.lastElementChild).toBe(count);
    await user.click(stack);
    expect(screen.getByLabelText("Current location")).toBeEmptyDOMElement();
    await user.click(card);
    expect(screen.getByLabelText("Current location")).toHaveTextContent("?ticket=ticket");
    expect(api.listTicketSessions).not.toHaveBeenCalled();
    expect(fetchConversationById).not.toHaveBeenCalled();
  });

  it("shows the ticket's number above its title on the card and in the open ticket", async () => {
    ticket = { ...ticket, number: 412 };
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    // On the card it's plain text, so the card stays one link.
    expect(within(card).getByTestId("ticket-number")).toHaveTextContent("T-412");
    expect(within(card).queryAllByRole("link")).toHaveLength(0);
    cleanup();

    const onExpandedChange = vi.fn();
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
        onExpandedChange={onExpandedChange}
      />,
    );
    // The number above the title copies rather than navigating.
    const number = await screen.findByRole("button", { name: "Copy T-412" });
    // The bar names the ticket by number, stage and title; only the title gives way to truncation.
    const bar = screen.getByTestId("ticket-bar-heading");
    expect(bar).toHaveAttribute("title", expect.stringMatching(/^T-412 · .+ · Ship the board$/));
    expect(bar.firstElementChild).toHaveTextContent(/^T-412 ·$/);
    expect(bar.firstElementChild).toHaveClass("shrink-0");
    expect(bar.lastElementChild).toHaveTextContent(/^Ship the board$/);
    expect(bar.lastElementChild).toHaveClass("truncate");
    expect(number.closest("a")).toBeNull();
  });

  it("shows four phases and human-input labels, without filter controls", async () => {
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    await screen.findByRole("region", { name: "Open" });
    const board = screen.getByRole("region", { name: "Shipping ticket board" });
    expect(
      within(board)
        .getAllByRole("region")
        .map((lane) => lane.getAttribute("aria-label")),
    ).toEqual(["Open", "Working", "Review", "Done"]);
    // The completed lane starts collapsed; expanding it shows its icon like the others.
    fireEvent.click(within(board).getByRole("button", { name: "Expand Done" }));
    for (const [label, icon, color] of [
      ["Open", "circle-dashed", "text-muted-foreground"],
      ["Working", "circle-dot", "text-session-active"],
      ["Review", "eye", "text-warning"],
      ["Done", "circle-check", "text-success"],
    ]) {
      const lane = within(board).getByRole("region", { name: label });
      expect(lane.querySelector(`.lucide-${icon}`)).toHaveClass(color);
    }
    expect(
      await screen.findByRole("link", { name: "Open ticket: Ship the board" }),
    ).toHaveAttribute("href", "/?ticket=ticket");
    // The open ask is the mark after the card's number, explained by its tooltip.
    expect(screen.getByRole("button", { name: "Needs response" })).toBeInTheDocument();
    expect(screen.queryByText("Created the ticket")).toBeNull();
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it.each([false, true])(
    "shows card labels as icons named at once on hover and focus, and keeps detail labels complete (needs response=%s)",
    async (needsResponse) => {
      ticket.labels = [
        { key: "source", value: "ISSUE-123" },
        { key: "status", value: "Waiting for the investigation to finish" },
        { key: "assignee", value: "PM" },
        { key: "area", value: "Board" },
        ...(needsResponse
          ? [
              { key: "needs-human", value: "approval" },
              { key: "epic", value: "Polish" },
            ]
          : []),
      ];
      const user = userEvent.setup();
      const { rerender } = renderBoard(
        <>
          <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />
          <LocationProbe />
        </>,
      );
      const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
      const strip = within(card).getByRole("group", { name: "Ticket labels" });
      const icons = within(strip).getAllByRole("img");
      // The assignee stays in the details, and the ask is the status mark by the number.
      expect(icons.map((icon) => icon.getAttribute("aria-label"))).toEqual(
        needsResponse
          ? [
              "source: ISSUE-123",
              "status: Waiting for the investigation to finish",
              "area: Board",
              "Epic: Polish",
            ]
          : ["source: ISSUE-123", "status: Waiting for the investigation to finish", "area: Board"],
      );
      expect(within(card).queryByText(/PM/)).toBeNull();
      for (const icon of icons) {
        expect(icon).toHaveAttribute("tabindex", "0");
        expect(icon).not.toHaveAttribute("title");
        expect(icon.closest("a")).toBe(card);
      }

      const status = icons[1];
      await user.hover(status);
      const tooltip = await screen.findByRole("tooltip");
      expect(tooltip).toHaveTextContent("status: Waiting for the investigation to finish");
      expect(card).not.toContainElement(tooltip);
      const content = document.querySelector('[data-slot="tooltip-content"]')!;
      fireEvent.click(content);
      expect(screen.getByLabelText("Current location")).toBeEmptyDOMElement();
      // The tooltip stays while the pointer moves onto it; Escape dismisses it.
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
      await user.unhover(status);
      fireEvent.focus(icons[0]);
      expect(await screen.findByRole("tooltip")).toHaveTextContent("source: ISSUE-123");
      fireEvent.blur(icons[0]);
      await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
      if (needsResponse) {
        fireEvent.focus(icons[3]);
        expect(await screen.findByRole("tooltip")).toHaveTextContent("Epic: Polish");
        fireEvent.blur(icons[3]);
      }
      fireEvent.click(status);
      expect(screen.getByLabelText("Current location")).toHaveTextContent("?ticket=ticket");

      rerender(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />,
      );
      expect(await screen.findByText("area: Board")).toBeInTheDocument();
      // The panel's assignee chip wraps a long role name rather than cutting it off.
      const assignee = screen.getByTestId("ticket-assignee");
      expect(assignee).toHaveTextContent("PM");
      expect(assignee).toHaveClass("whitespace-normal", "wrap-anywhere", "max-w-full");
      expect(assignee.querySelector(".truncate")).toBeNull();
      expect(screen.getByText("source: ISSUE-123")).not.toHaveClass("truncate");
      expect(screen.getByText("status: Waiting for the investigation to finish")).not.toHaveClass(
        "truncate",
      );
      expect(screen.queryByLabelText(/more labels?/)).toBeNull();
      expect(api.updateTicket).not.toHaveBeenCalled();
    },
  );

  it("shows a planned wait as its label, with no mark: no one has to act", async () => {
    ticket.labels = [
      { key: "waiting", value: "2026-12-06T10:00:00Z release is out" },
      { key: "risk", value: "perf" },
    ];
    ticket.wait = { kind: "until", on: ["2026-12-06T10:00:00Z release is out"] };
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    const strip = within(card).getByRole("group", { name: "Ticket labels" });
    expect(
      within(strip)
        .getAllByRole("img")
        .map((icon) => icon.getAttribute("aria-label")),
    ).toEqual([expect.stringMatching(/^Waiting until /), "Risk: perf"]);
    expect(within(card.parentElement!).queryByRole("button", { name: /^Waiting/ })).toBeNull();
  });

  it.each(["Moved to Review", "Updated the ticket", "Related to Other work", "Created the ticket"])(
    "leaves the board's own event line off the card: %s",
    async (text) => {
      ticket.latest_update = text;
      ticket.comment_count = 0;
      renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
      const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
      expect(within(card).queryByText(text)).toBeNull();
    },
  );

  it("shows the latest comment for the human after a later move or label edit", async () => {
    ticket.latest_update = "Moved to Review";
    ticket.comment_count = 2;
    ticket.latest_comment = {
      text: "Ship it Friday",
      user_id: "alice@example.com",
      session_id: null,
      by_person: true,
      position: 3,
      created_at: 1_700_000_000,
    };
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    const line = within(card).getByTestId("ticket-status-line");
    expect(line).toHaveTextContent("Ship it Friday");
    expect(line.title).toMatch(/^Latest comment by Alice, /);
    expect(within(card).queryByText("Moved to Review")).toBeNull();
  });

  it("keeps the board's collapsed columns in lane view, with lanes only from open columns", async () => {
    // WHY: dozens of past requesters whose work is all finished shouldn't each get a lane.
    const user = userEvent.setup();
    const finished: ProjectTicket = {
      ...ticket,
      id: "finished",
      title: "Old work",
      stage_id: "done",
      labels: [],
      requested_by: "ann.lee@example.com",
    };
    ticket = { ...ticket, labels: [], requested_by: "bob.ray@example.com" };
    vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
      data: [ticket, finished].filter((item) => item.stage_id === options?.stage_id),
      has_more: false,
      last_id: null,
    }));
    renderBoard(
      <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />,
      "/?group=owner",
    );
    // The completed column starts collapsed, as on the ungrouped board.
    const expand = await screen.findByRole("button", { name: "Expand Done" });
    await waitFor(() =>
      expect(screen.getByTestId("ticket-board-strip-only-lanes")).toHaveTextContent(
        "1 more lane has tickets only in Done.",
      ),
    );
    expect(
      screen.getAllByTestId("ticket-board-lane").map((lane) => lane.getAttribute("aria-label")),
    ).toEqual(["Bob lane"]);
    expect(screen.queryByRole("link", { name: "Open ticket: Old work" })).toBeNull();
    // The sticky stage headers are opaque and above the cards, whose icons stay inside them.
    const header = screen.getByTestId("ticket-board-lane-header");
    expect(header).toHaveClass("sticky", "z-20", "bg-background");
    expect(header.className).not.toMatch(/bg-background\//);
    expect(
      screen.getByRole("link", { name: "Open ticket: Ship the board" }).parentElement,
    ).toHaveClass("relative", "isolate");
    // The collapsed column keeps the header one row tall; its name shows in each lane.
    expect(within(header).getByRole("heading", { name: /Done/ })).toHaveTextContent(/^Done1$/);
    expect(
      within(screen.getByRole("region", { name: "Bob lane" })).getByLabelText("Done: 0 tickets"),
    ).toHaveTextContent("Done");

    await user.click(expand);
    expect(await screen.findByRole("link", { name: "Open ticket: Old work" })).toBeInTheDocument();
    expect(localStorage.getItem("omnigent.ticketBoard.collapsed.project.done")).toBe("0");
    expect(screen.queryByTestId("ticket-board-strip-only-lanes")).toBeNull();

    // Collapsing from lane view is the same choice the ungrouped board reads.
    await user.click(screen.getByRole("button", { name: "Collapse Open" }));
    expect(localStorage.getItem("omnigent.ticketBoard.collapsed.project.open")).toBe("1");
    expect(screen.getByRole("button", { name: "Expand Open" })).toBeInTheDocument();
  });

  it("groups the board into swim lanes by owner, and remembers the choice", async () => {
    const user = userEvent.setup();
    const other: ProjectTicket = {
      ...ticket,
      id: "other",
      title: "Fix the lane counts",
      stage_id: "open",
      labels: [],
      requested_by: "ann.lee@example.com",
    };
    ticket = { ...ticket, labels: [], requested_by: "bob.ray@example.com" };
    vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
      data: [ticket, other].filter((item) => item.stage_id === options?.stage_id),
      has_more: false,
      last_id: null,
    }));
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    expect(screen.queryByTestId("ticket-board-lanes")).toBeNull();

    await user.click(screen.getByTestId("ticket-board-group"));
    expect(screen.queryByRole("menuitemradio", { name: "Requester" })).toBeNull();
    await user.click(await screen.findByRole("menuitemradio", { name: "Owner" }));

    const lanes = await screen.findAllByTestId("ticket-board-lane");
    expect(lanes.map((lane) => lane.getAttribute("aria-label"))).toEqual(["Ann lane", "Bob lane"]);
    expect(
      within(lanes[0]!).getByRole("link", { name: "Open ticket: Fix the lane counts" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("ticket-board-group")).toHaveAccessibleName("Group: Owner");
    expect(localStorage.getItem("omnigent.ticketBoard.group.project")).toBe("owner");

    // A lane folds to its heading.
    await user.click(within(lanes[0]!).getByRole("button", { name: /Ann/ }));
    expect(within(lanes[0]!).queryByRole("link")).toBeNull();
  });

  it("moves a handed-over ticket to its owner's lane", async () => {
    const other: ProjectTicket = {
      ...ticket,
      id: "other",
      title: "Fix the lane counts",
      labels: [],
      requested_by: "ann.lee@example.com",
      owner_id: "bob.ray@example.com",
    };
    ticket = { ...ticket, labels: [], requested_by: "ann.lee@example.com" };
    vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
      data: [ticket, other].filter((item) => item.stage_id === options?.stage_id),
      has_more: false,
      last_id: null,
    }));
    renderBoard(
      <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />,
      "/?group=owner",
    );
    const lanes = await screen.findAllByTestId("ticket-board-lane");
    expect(lanes.map((lane) => lane.getAttribute("aria-label"))).toEqual(["Ann lane", "Bob lane"]);
    expect(
      within(lanes[1]!).getByRole("link", { name: "Open ticket: Fix the lane counts" }),
    ).toBeInTheDocument();
  });

  it.each([
    ["a saved choice", "/"],
    ["a link", "/?group=requester"],
  ])("reads %s to group by requester as grouping by owner", async (_name, entry) => {
    if (entry === "/") localStorage.setItem("omnigent.ticketBoard.group.project", "requester");
    ticket = { ...ticket, labels: [], requested_by: "ann.lee@example.com" };
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />, entry);
    expect(await screen.findByTestId("ticket-board-lane")).toHaveAccessibleName("Ann lane");
    expect(screen.getByTestId("ticket-board-group")).toHaveAccessibleName("Group: Owner");
  });

  it("marks lane counts with + while a stage has more to load", async () => {
    ticket = { ...ticket, labels: [{ key: "kind", value: "fix" }] };
    vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
      data: options?.stage_id === ticket.stage_id ? [ticket] : [],
      has_more: options?.stage_id === ticket.stage_id,
      last_id: ticket.id,
    }));
    renderBoard(
      <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />,
      "/?group=kind",
    );
    const lane = await screen.findByTestId("ticket-board-lane");
    expect(within(lane).getByRole("button", { name: /fix/ })).toHaveTextContent("fix1+");
    expect(screen.getByRole("button", { name: /Load more in/ })).toBeInTheDocument();
  });

  it("shows a shared link's grouping without changing the saved choice", async () => {
    ticket = { ...ticket, labels: [{ key: "kind", value: "fix" }] };
    renderBoard(
      <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />,
      "/?group=kind",
    );
    const lane = await screen.findByTestId("ticket-board-lane");
    expect(lane).toHaveAccessibleName("fix lane");
    expect(localStorage.getItem("omnigent.ticketBoard.group.project")).toBeNull();
  });

  it("shows the open question, not a later note, while an ask is open", async () => {
    // WHY: a worker's later note ("Attached the log") must not bury what the card waits on.
    ticket.comment_count = 3;
    ticket.latest_comment = {
      text: "Attached the verification log",
      user_id: null,
      session_id: "sess_worker",
      by_person: false,
      position: 5,
      created_at: 1_700_000_100,
    };
    ticket.waiting_on = {
      reason: "owner",
      responders: ["alice@example.com"],
      raised_by_user_id: null,
      raised_at: 1_700_000_000,
      ask_position: 4,
      question: "Should this ship **Friday** or Monday?",
    };
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    const line = within(card).getByTestId("ticket-status-line");
    expect(line).toHaveTextContent("Should this ship Friday or Monday?");
    expect(line.title).toMatch(/^Open question, asked /);
    expect(within(card).queryByText("Attached the verification log")).toBeNull();
  });

  it("falls back to the last real update when the server found no comment", async () => {
    ticket.latest_update = "Confirmed the issue is resolved";
    ticket.comment_count = 1;
    ticket.latest_comment = null;
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    const line = within(card).getByTestId("ticket-status-line");
    expect(line).toHaveTextContent("Confirmed the issue is resolved");
    expect(line).not.toHaveAttribute("title");
  });

  it("folds new comments into the comment count", async () => {
    ticket.comment_count = 3;
    ticket.new_comment_count = 2;
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    expect(within(card).getByLabelText("3 comments, 2 new")).toHaveTextContent("3");
    expect(within(card).queryByText("+2")).toBeNull();
  });

  it.each(["Created the ticket", "Confirmed the issue is resolved"])(
    "retains a real comment preview: %s",
    async (text) => {
      ticket.latest_update = text;
      ticket.comment_count = 1;
      renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
      const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
      expect(within(card).getByText(text)).toBeInTheDocument();
    },
  );

  it("shows a collapsed complete stage's load error and retries it, instead of a count", async () => {
    let failDone = true;
    vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => {
      if (options?.stage_id === "done" && failDone) throw new Error("Server unavailable");
      return {
        data: options?.stage_id === "done" ? [{ ...ticket, id: "shipped", stage_id: "done" }] : [],
        has_more: false,
        last_id: null,
      };
    });
    const user = userEvent.setup();
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const done = await screen.findByRole("region", { name: "Done" });
    expect(within(done).getByRole("button", { name: "Expand Done" })).toBeInTheDocument();
    const retry = await within(done).findByRole("button", {
      name: "Couldn't load Done tickets: Server unavailable. Try again",
    });
    expect(within(done).queryByText("0")).toBeNull();
    failDone = false;
    await user.click(retry);
    expect(await within(done).findByText("1")).toBeInTheDocument();
    expect(within(done).queryByRole("button", { name: /Couldn't load/ })).toBeNull();
    expect(within(done).getByRole("button", { name: "Expand Done" })).toBeInTheDocument();
  });

  it("filters to the viewer's tickets on request and remembers it per project", async () => {
    vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
      data:
        options?.stage_id === ticket.stage_id
          ? options?.mine
            ? [{ ...ticket, id: "mine", title: "Mine only" }]
            : [ticket]
          : [],
      has_more: false,
      last_id: null,
    }));
    const board = renderBoard(
      <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />,
    );
    await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    expect(screen.getByRole("button", { name: "All tickets" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );

    fireEvent.click(screen.getByRole("button", { name: "Your tickets" }));

    await screen.findByRole("link", { name: "Open ticket: Mine only" });
    expect(screen.queryByRole("link", { name: "Open ticket: Ship the board" })).toBeNull();
    expect(api.listTickets).toHaveBeenCalledWith(
      "project",
      expect.objectContaining({ stage_id: "open", mine: true }),
    );
    board.unmount();
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    await screen.findByRole("link", { name: "Open ticket: Mine only" });
    expect(screen.getByRole("button", { name: "Your tickets" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("renders configured lane order, instructions and the first starting lane", async () => {
    ticket.stage_id = "investigating";
    vi.mocked(api.getTicketStages).mockResolvedValue({
      stages: [
        { id: "new", name: "New", instructions: "", is_complete: false },
        {
          id: "investigating",
          name: "Investigating",
          instructions: "Gather evidence before resolving.",
          is_complete: false,
          color: "purple",
          icon: "search",
        },
        {
          id: "resolved",
          name: "Resolved",
          instructions: "",
          is_complete: true,
          color: "blue",
          icon: "rocket",
        },
      ],
      initial_stage_id: "new",
    });
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const investigating = await screen.findByRole("region", { name: "Investigating" });
    const initial = screen.getByRole("region", { name: "New" });
    const board = screen.getByRole("region", { name: "Shipping ticket board" });
    expect(investigating.querySelector(".lucide-search")).toHaveClass("text-purple-600");
    const badge = within(investigating)
      .getByText("Investigating")
      .closest('[data-slot="hover-card-trigger"]')!;
    expect(badge).toHaveClass("bg-purple-500/10");
    // The completed lane starts collapsed; expanded, it shows its configured icon.
    fireEvent.click(screen.getByRole("button", { name: "Expand Resolved" }));
    expect(
      screen.getByRole("region", { name: "Resolved" }).querySelector(".lucide-rocket"),
    ).toHaveClass("text-session-active");
    expect(
      within(board)
        .getAllByRole("region")
        .map((lane) => lane.getAttribute("aria-label")),
    ).toEqual(["New", "Investigating", "Resolved"]);
    const instructions = "Gather evidence before resolving.";
    expect(screen.queryByText(instructions)).toBeNull();
    expect(badge).not.toHaveAttribute("title");
    fireEvent.pointerEnter(badge, { pointerType: "mouse" });
    const description = await screen.findByText(instructions);
    expect(description.closest('[data-slot="hover-card-content"]')).toHaveClass(
      "bg-popover",
      "shadow-menu",
    );
    expect(within(investigating).queryByText(instructions)).toBeNull();
    fireEvent.pointerLeave(badge, { pointerType: "mouse" });
    await waitFor(() => expect(screen.queryByText(instructions)).toBeNull());
    fireEvent.focus(badge);
    expect(await screen.findByText(instructions)).toHaveAttribute(
      "id",
      badge.getAttribute("aria-describedby"),
    );
    fireEvent.blur(badge);
    await waitFor(() => expect(screen.queryByText(instructions)).toBeNull());
    expect(within(initial).getByRole("link", { name: "New ticket" })).toHaveAttribute(
      "href",
      "/?ticket=new",
    );
    expect(within(board).getAllByRole("link", { name: "New ticket" })).toHaveLength(1);
    expect(
      await within(investigating).findByRole("link", { name: "Open ticket: Ship the board" }),
    ).toBeInTheDocument();
    expect(
      within(investigating).getByRole("button", { name: "Needs response" }),
    ).toBeInTheDocument();
    expect(api.listTickets).toHaveBeenCalledWith("project", {
      stage_id: "investigating",
      after: undefined,
    });
  });

  it("does not show default lanes when a capable server cannot load its stages", async () => {
    vi.mocked(api.getTicketStages).mockRejectedValue(new Error("Stages unavailable"));
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Stages unavailable");
    expect(screen.queryByRole("region", { name: "Open" })).toBeNull();
    expect(api.listTickets).not.toHaveBeenCalled();
  });

  it("names the running agent and how long on the spinner, not in the card's footer", async () => {
    ticket.has_running_agents = true;
    ticket.working = { name: "Platform Engineer", since: Date.now() / 1000 - 12 * 60 - 5 };
    const unnamed = {
      ...ticket,
      id: "unnamed",
      title: "Other work",
      working: { name: "", since: Date.now() / 1000 - 20 },
    };
    vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
      data: options?.stage_id === ticket.stage_id ? [ticket, unnamed] : [],
      has_more: false,
      last_id: unnamed.id,
    }));
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    const spinner = within(card).getByRole("img", { name: "Platform Engineer · working 12m" });
    expect(card).not.toHaveTextContent(/working 12m/);
    fireEvent.focus(spinner);
    expect((await screen.findByRole("tooltip")).textContent).toContain(
      "Platform Engineer · working 12m",
    );
    // No name reads "An agent", and under a minute there's no time.
    const other = screen.getByRole("link", { name: "Open ticket: Other work" });
    expect(within(other).getByRole("img", { name: "An agent · working" })).toBeInTheDocument();
  });

  it.each([false, null, undefined])(
    "refreshes projected running activity to %s without session lookups",
    async (activity) => {
      ticket.has_running_agents = true;
      const quiet = { ...ticket, id: "quiet", title: "Other work", has_running_agents: false };
      vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
        data: options?.stage_id === ticket.stage_id ? [ticket, quiet] : [],
        has_more: false,
        last_id: quiet.id,
      }));
      const { client } = renderBoard(
        <ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />,
      );
      const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
      expect(within(card).getByRole("img", { name: "Running" })).toBeInTheDocument();
      expect(within(card).getByTestId("running-dot")).toBeInTheDocument();
      // The mark sits over the card, outside its link, so it stays its own control.
      expect(
        within(card.parentElement!).getByRole("button", { name: /^Needs response/ }),
      ).toBeInTheDocument();
      expect(card).toHaveAttribute("href", "/?ticket=ticket");
      expect(
        within(screen.getByRole("link", { name: "Open ticket: Other work" })).queryByRole("img", {
          name: "Running",
        }),
      ).toBeNull();
      ticket = { ...ticket, has_running_agents: activity };
      await act(async () =>
        client.refetchQueries({ queryKey: ["project-tickets", "project", "board"] }),
      );
      await waitFor(() => expect(within(card).queryByRole("img", { name: "Running" })).toBeNull());
      // The mark sits over the card, outside its link, so it stays its own control.
      expect(
        within(card.parentElement!).getByRole("button", { name: /^Needs response/ }),
      ).toBeInTheDocument();
      ticket = { ...ticket, has_running_agents: true };
      await act(async () =>
        client.refetchQueries({ queryKey: ["project-tickets", "project", "board"] }),
      );
      expect(await within(card).findByRole("img", { name: "Running" })).toBeInTheDocument();
      expect(api.listTicketSessions).not.toHaveBeenCalled();
      expect(fetchConversationById).not.toHaveBeenCalled();
    },
  );

  // Merged and Cancelled both end tickets; Cancelled ones aren't delivered.
  const END_STAGES: api.TicketStages = {
    stages: [
      { id: "open", name: "Open", instructions: "", is_complete: false, outcome: null },
      { id: "review", name: "Review", instructions: "", is_complete: false, outcome: null },
      { id: "merged", name: "Merged", instructions: "", is_complete: true, outcome: "done" },
      {
        id: "cancelled",
        name: "Cancelled",
        instructions: "",
        is_complete: true,
        outcome: "cancelled",
      },
    ],
    initial_stage_id: "open",
  };

  it("links a merged ticket's commit only when the project names its GitHub repository", async () => {
    const sha = "6f3cdf49105bdf8aae5adc2723b3362162665fcb";
    vi.mocked(api.getTicketStages).mockResolvedValue(structuredClone(END_STAGES));
    ticket = { ...ticket, stage_id: "merged", labels: [{ key: "approved", value: sha }] };
    const panel = () =>
      renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />,
      );
    // The default project has no repository, so the SHA stays plain text.
    panel();
    await screen.findByTestId("ticket-gate-approved");
    expect(screen.queryByRole("link", { name: /^Open commit/ })).toBeNull();
    cleanup();
    vi.mocked(projectsApi.getProject).mockResolvedValue({
      id: "project",
      name: "Shipping",
      config: { repository: { url: "https://github.com/acme/widgets.git" } },
    });
    panel();
    expect(
      await screen.findByRole("link", { name: "Open commit 6f3cdf4 on GitHub" }),
    ).toHaveAttribute("href", `https://github.com/acme/widgets/commit/${sha}`);
  });

  it("folds several end stages into one Finished strip with their split", async () => {
    vi.mocked(api.getTicketStages).mockResolvedValue(structuredClone(END_STAGES));
    const finished = [
      { ...ticket, id: "merged-1", title: "Shipped one", stage_id: "merged" },
      { ...ticket, id: "merged-2", title: "Shipped two", stage_id: "merged" },
      { ...ticket, id: "dropped", title: "Dropped one", stage_id: "cancelled" },
    ];
    vi.mocked(api.listTickets).mockImplementation(async (_projectId, options) => ({
      data: [ticket, ...finished].filter((item) => item.stage_id === options?.stage_id),
      has_more: false,
      last_id: null,
    }));
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const strip = await screen.findByTestId("finished-stages-strip");
    await waitFor(() =>
      expect(within(strip).getByTestId("finished-stages-count")).toHaveTextContent("3"),
    );
    const expand = within(strip).getByRole("button", { name: /^Expand finished stages/ });
    expect(expand).toHaveAccessibleName("Expand finished stages. Finished: 2 Merged, 1 Cancelled");
    expect(screen.queryByRole("region", { name: "Merged" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Cancelled" })).toBeNull();

    fireEvent.click(expand);
    expect(await screen.findByRole("region", { name: "Merged" })).toBeVisible();
    expect(screen.getByRole("region", { name: "Cancelled" })).toBeVisible();
    expect(screen.queryByTestId("finished-stages-strip")).toBeNull();
    expect(await screen.findByRole("link", { name: "Open ticket: Dropped one" })).toBeVisible();

    // Folding either end lane folds the group again.
    fireEvent.click(screen.getByRole("button", { name: "Collapse Cancelled" }));
    expect(await screen.findByTestId("finished-stages-strip")).toBeVisible();
    expect(screen.queryByRole("region", { name: "Merged" })).toBeNull();
  });

  it("finishes a ticket in any end stage, and reopens it from a cancelled one", async () => {
    vi.mocked(api.getTicketStages).mockResolvedValue(structuredClone(END_STAGES));
    ticket.stage_id = "merged";
    const user = userEvent.setup();
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    await user.click(await screen.findByRole("combobox", { name: "Ticket stage" }));
    const finishAs = screen.getByRole("group", { name: "Finish as" });
    expect(
      within(finishAs)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Merged", "Cancelled"]);
    await user.click(within(finishAs).getByRole("option", { name: "Cancelled" }));
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenLastCalledWith("project", "ticket", {
        stage_id: "cancelled",
      }),
    );
    const reopen = await screen.findByRole("button", { name: "Reopen: move back to Open" });
    await user.click(reopen);
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenLastCalledWith("project", "ticket", { stage_id: "open" }),
    );
  });

  it("moves between project stages without special actions and preserves ordinary content", async () => {
    ticket.stage_id = "verifying";
    ticket.description = "Gather recovery evidence.";
    vi.mocked(api.getTicketStages).mockResolvedValue({
      stages: [
        {
          id: "verifying",
          name: "Verifying",
          instructions: "Confirm recovery before resolving.",
          is_complete: false,
          color: "orange",
          icon: "wrench",
        },
        { id: "done", name: "Done", instructions: "", is_complete: false },
        { id: "resolved", name: "Resolved", instructions: "", is_complete: false },
        { id: "archived", name: "Archived", instructions: "", is_complete: true },
      ],
      initial_stage_id: "verifying",
    });
    const user = userEvent.setup();
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    await waitFor(() =>
      expect(
        screen.getByRole("combobox", { name: "Ticket stage" }).querySelector(".lucide-wrench"),
      ).toHaveClass("text-orange-600"),
    );
    expect(screen.queryByText("Confirm recovery before resolving.")).toBeNull();
    await user.click(screen.getByRole("combobox", { name: "Ticket stage" }));
    await user.click(screen.getByRole("option", { name: "Done" }));
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenLastCalledWith("project", "ticket", { stage_id: "done" }),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    await user.click(screen.getByRole("combobox", { name: "Ticket stage" }));
    await user.click(screen.getByRole("option", { name: "Resolved" }));
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenLastCalledWith("project", "ticket", {
        stage_id: "resolved",
      }),
    );
    await user.click(screen.getByRole("combobox", { name: "Ticket stage" }));
    await user.click(screen.getByRole("option", { name: "Archived" }));
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenLastCalledWith("project", "ticket", {
        stage_id: "archived",
      }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(ticket.labels).toEqual([{ key: "needs-human", value: "approval" }]);
    expect(ticket.description).toBe("Gather recovery evidence.");
    expect(screen.getByText("Gather recovery evidence.")).toBeInTheDocument();
    expect(screen.getByText("Needs response")).toBeInTheDocument();
  });

  it("hands a shared project's ticket to another member and says so in its activity", async () => {
    vi.mocked(projectsApi.listProjectShares).mockResolvedValue({
      owner_user_id: "local",
      data: [{ user_id: "bob.ray@example.com", created_at: 1 }],
    });
    ticket = { ...ticket, labels: [], requested_by: "local", owner_id: "local" };
    vi.mocked(api.setTicketOwner).mockImplementation(async (_project, _ticket, ownerId) => {
      ticket = { ...ticket, owner_id: ownerId };
      return ticket;
    });
    vi.mocked(api.listTicketEvents).mockImplementation(async (_project, _ticket, _after, kind) => ({
      data: kind
        ? []
        : [
            {
              id: "handed",
              ticket_id: "ticket",
              position: 0,
              kind: "updated",
              user_id: "local",
              session_id: null,
              agent_id: null,
              created_at: 1000,
              payload: { changes: { owner_id: "bob.ray@example.com" } },
            },
          ],
      has_more: false,
      last_position: 0,
    }));
    const user = userEvent.setup();
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const picker = await screen.findByRole("combobox", { name: "Ticket owner" });
    expect(picker).toHaveTextContent("(you)");
    await user.click(picker);
    await user.click(await screen.findByRole("option", { name: /Bob Ray/ }));
    await waitFor(() =>
      expect(api.setTicketOwner).toHaveBeenCalledWith("project", "ticket", "bob.ray@example.com"),
    );
    await waitFor(() =>
      expect(screen.getByRole("combobox", { name: "Ticket owner" })).toHaveTextContent("Bob Ray"),
    );
    expect(api.updateTicket).not.toHaveBeenCalled();
    const activity = await screen.findByRole("region", { name: "Ticket activity" });
    await waitFor(() => expect(activity).toHaveTextContent("made Bob the owner"));
  });

  it("shows no owner picker on a project nobody else shares", async () => {
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    await screen.findByRole("combobox", { name: "Ticket stage" });
    await waitFor(() => expect(projectsApi.listProjectShares).toHaveBeenCalledWith("project"));
    await act(async () => {});
    expect(screen.queryByRole("combobox", { name: "Ticket owner" })).toBeNull();
  });

  it("shows a handed-on ticket's owner on its card, not its requester", async () => {
    ticket = {
      ...ticket,
      labels: [],
      requested_by: "ann.lee@example.com",
      owner_id: "bob.ray@example.com",
    };
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    const owner = within(card).getByTestId("ticket-requester");
    expect(owner).toHaveAccessibleName(/^Owner: Bob/);
    // Initials only, named at once on hover or focus, so the footer keeps to one line.
    expect(card).not.toHaveTextContent("Bob");
    expect(card).not.toHaveTextContent("Ann");
    expect(owner).not.toHaveAttribute("title");
    expect(owner).toHaveAttribute("tabindex", "0");
    fireEvent.focus(owner);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/^Owner: Bob/);
  });

  // The cap counts the +N chip, and one tooltip must name everyone, folded or not; a stack
  // that drew three icons plus +N, or named only the folded ones, still reads as plausible code.
  it("stacks a card's agents as at most three chips with one tooltip naming everyone", async () => {
    ticket.agents = ["Lead", "Reviewer", "Platform Engineer", "Docs Writer", "Analyst"].map(
      (persona) => ({ agent_name: "claude-native-ui", harness: "claude-native", persona }),
    );
    const user = userEvent.setup();
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const stack = await screen.findByTestId("ticket-agents");
    const everyone = "Lead, Reviewer, Platform Engineer, Docs Writer, Analyst";
    expect(stack).toHaveAttribute("role", "img");
    expect(stack).toHaveAccessibleName(`Involved: ${everyone}`);
    expect(stack).toHaveAttribute("tabindex", "0");
    // Chips overlap by half and stay opaque; dark themes' card color is translucent.
    expect(stack).toHaveClass("-space-x-3");
    expect([...stack.children].map((chip) => chip.textContent)).toEqual(["L", "R", "+3"]);
    for (const chip of stack.children) {
      expect(chip).toHaveClass("bg-card-solid", "ring-card-solid");
      expect(chip.className).not.toMatch(/(^| )(bg|ring)-card( |$)|hover:/);
      expect(chip).not.toHaveAttribute("tabindex");
      expect(chip).not.toHaveAttribute("title");
    }
    const named = (tooltip: HTMLElement) => tooltip.textContent;
    await user.hover(stack.children[2] as HTMLElement);
    expect(named(await screen.findByRole("tooltip"))).toBe(
      `Involved${everyone.replaceAll(", ", "")}`,
    );
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    await user.unhover(stack);
    fireEvent.focus(stack);
    expect(named(await screen.findByRole("tooltip"))).toBe(
      `Involved${everyone.replaceAll(", ", "")}`,
    );
  });

  it("folds a cut agent list into a bare + that the name and tooltip agree with", async () => {
    ticket.agents = ["Lead", "Reviewer", "Analyst"].map((persona) => ({
      agent_name: "claude-native-ui",
      harness: "claude-native",
      persona,
    }));
    ticket.agents_has_more = true;
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const stack = await screen.findByTestId("ticket-agents");
    expect([...stack.children].map((chip) => chip.textContent)).toEqual(["L", "R", "+"]);
    expect(stack).toHaveAccessibleName("Involved: Lead, Reviewer, Analyst, and others");
    fireEvent.focus(stack);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(/Analyst.*and others$/);
  });

  it("keeps snapshot and legacy history readable after stage rename or removal", async () => {
    vi.mocked(api.getTicketStages).mockResolvedValue({
      stages: [
        { id: "open", name: "New", instructions: "", is_complete: false },
        { id: "done", name: "Closed", instructions: "", is_complete: true },
      ],
      initial_stage_id: "open",
    });
    vi.mocked(api.listTicketEvents).mockImplementation(async (_project, _ticket, _after, kind) => ({
      data: kind
        ? []
        : [
            {
              id: "custom",
              ticket_id: "ticket",
              position: 0,
              kind: "updated",
              user_id: "local",
              session_id: null,
              agent_id: null,
              created_at: 1000,
              payload: {
                changes: { stage_id: "removed" },
                stage: {
                  id: "removed",
                  name: "Investigating",
                  is_complete: false,
                  color: "purple",
                  icon: "search",
                },
              },
            },
            {
              id: "legacy",
              ticket_id: "ticket",
              position: 1,
              kind: "updated",
              user_id: "local",
              session_id: null,
              agent_id: null,
              created_at: 1000,
              payload: { changes: { status: "done" } },
            },
          ],
      has_more: false,
      last_position: 1,
    }));
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const activity = await screen.findByRole("region", { name: "Ticket activity" });
    expect(await within(activity).findByText("Investigating")).toBeInTheDocument();
    expect(activity.querySelector(".lucide-search")).toHaveClass("text-purple-600");
    expect(activity.querySelector(".lucide-circle-check")).toHaveClass("text-success");
    expect(within(activity).getByText("Done")).toBeInTheDocument();
    expect(within(activity).queryByText("Closed")).toBeNull();
    expect(await screen.findByRole("combobox", { name: "Ticket stage" })).toHaveTextContent("New");
  });

  it("creates a title-only ticket without creating a session", async () => {
    const onCreated = vi.fn();
    const onExpandedChange = vi.fn();
    const props = {
      projectName: "Shipping",
      ticketId: "new",
      onClose: vi.fn(),
      onCreated,
      onExpandedChange,
    };
    const { rerender } = renderBoard(<ProjectTicketPanel {...props} />);
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "A small task" } });
    fireEvent.click(screen.getByRole("button", { name: "Expand ticket" }));
    expect(onExpandedChange).toHaveBeenLastCalledWith(true);
    rerender(<ProjectTicketPanel {...props} expanded />);
    expect(screen.getByLabelText("Title")).toHaveValue("A small task");
    fireEvent.click(screen.getByRole("button", { name: "Restore ticket panel" }));
    expect(onExpandedChange).toHaveBeenLastCalledWith(false);
    rerender(<ProjectTicketPanel {...props} expanded={false} />);
    expect(screen.getByLabelText("Title")).toHaveValue("A small task");
    fireEvent.click(screen.getByRole("button", { name: "Create ticket" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith("ticket"));
    expect(api.createTicket).toHaveBeenCalledWith("project", {
      title: "A small task",
      description: "",
    });
    expect(projectsApi.createProject).not.toHaveBeenCalled();
  });

  it("files a new ticket with Ctrl+Enter but not plain Enter", async () => {
    const onCreated = vi.fn();
    const { unmount } = renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="new"
        onClose={vi.fn()}
        onCreated={onCreated}
      />,
    );
    const description = screen.getByLabelText(/Description/);
    fireEvent.keyDown(description, { key: "Enter", ctrlKey: true });
    expect(api.createTicket).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Keyboard task" } });
    fireEvent.change(description, { target: { value: "Line one" } });
    fireEvent.keyDown(description, { key: "Enter" });
    fireEvent.keyDown(description, { key: "Enter", ctrlKey: true, shiftKey: true });
    expect(api.createTicket).not.toHaveBeenCalled();
    fireEvent.keyDown(description, { key: "Enter", ctrlKey: true });
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith("ticket"));
    expect(api.createTicket).toHaveBeenCalledTimes(1);
    expect(api.createTicket).toHaveBeenCalledWith("project", {
      title: "Keyboard task",
      description: "Line one",
    });
    unmount();
  });

  // The comment box and its form both see Enter; a send that also reached the form's
  // Ctrl/Cmd+Enter would post twice, which reading the handler alone doesn't show.
  it.each([
    {
      setting: "Enter",
      mobile: false,
      send: { key: "Enter" },
      notSend: { key: "Enter", shiftKey: true },
    },
    {
      setting: "Enter",
      mobile: false,
      send: { key: "Enter", ctrlKey: true },
      notSend: { key: "Enter", altKey: true },
    },
    {
      setting: "Ctrl+Enter",
      mobile: false,
      send: { key: "Enter", ctrlKey: true },
      notSend: { key: "Enter" },
    },
    { setting: "Enter", mobile: true, send: null, notSend: { key: "Enter", ctrlKey: true } },
  ])(
    "posts a comment with the chat send key ($setting, mobile $mobile)",
    async ({ setting, mobile, send, notSend }) => {
      if (setting === "Ctrl+Enter") writeSubmitWithModEnter(true);
      vi.mocked(useIsMobileViewport).mockReturnValue(mobile);
      renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />,
      );
      const box = await screen.findByLabelText<HTMLTextAreaElement>("Add a comment");
      // An empty box sends nothing, and the key is still taken rather than reaching the form.
      fireEvent.keyDown(box, send ?? { key: "Enter" });
      fireEvent.change(box, { target: { value: "Looks good" } });
      for (const held of [notSend, { ...(send ?? notSend), keyCode: 229 }])
        fireEvent.keyDown(box, held);
      if (send) fireEvent.keyDown(box, { ...send, repeat: true });
      expect(api.commentOnTicket).not.toHaveBeenCalled();
      if (notSend.altKey) expect(box).toHaveValue("Looks good\n");
      if (send) fireEvent.keyDown(box, send);
      else fireEvent.click(screen.getByRole("button", { name: "Comment" }));
      await waitFor(() => expect(api.commentOnTicket).toHaveBeenCalledTimes(1));
      expect(api.commentOnTicket).toHaveBeenCalledWith("project", "ticket", {
        text: "Looks good",
        outputs: [],
      });
    },
  );

  it("lists saved links with the ticket's files, newest first, opening in a new tab", async () => {
    const fileUrl = `/v1/projects/${"a".repeat(32)}/files/${"b".repeat(32)}/content`;
    const savedUrl = `/v1/projects/${"a".repeat(32)}/files/${"c".repeat(32)}/content`;
    const event = (position: number, payload: Record<string, unknown>): TicketEvent => ({
      id: `event${position}`,
      ticket_id: ticket.id,
      position,
      kind: "output",
      user_id: null,
      session_id: null,
      agent_id: null,
      payload,
      created_at: 1000 + position,
    });
    vi.mocked(api.listTicketEvents).mockResolvedValue({
      data: [
        event(0, { type: "artifact", url: fileUrl }),
        event(1, { type: "link", url: "https://status.example.com/incidents/481" }),
        event(2, { type: "artifact", url: savedUrl }),
      ],
      has_more: false,
      last_position: 2,
    });
    const projectFile = (url: string, fields: Partial<api.ProjectFile>): api.ProjectFile => ({
      id: url,
      filename: "outline.md",
      title: "Outline",
      bytes: 38,
      content_type: "text/markdown",
      created_at: 1000,
      kind: "artifact",
      ticket_id: ticket.id,
      url,
      in_project: false,
      folder: null,
      ...fields,
    });
    vi.mocked(api.getProjectFile).mockImplementation(async (url) =>
      url === savedUrl
        ? projectFile(url, {
            filename: "Guide draft",
            title: "Guide draft",
            bytes: 0,
            content_type: "text/uri-list",
            kind: "link",
            link_url: "https://docs.google.com/document/d/abc/edit",
          })
        : projectFile(url, {}),
    );
    vi.mocked(api.listProjectLibrary).mockResolvedValue({ files: [], folders: [] });
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const attachments = await screen.findByRole("region", { name: "Attachments" });
    const saved = await within(attachments).findByRole("link", { name: /Guide draft/ });
    expect(saved).toHaveAttribute("href", "https://docs.google.com/document/d/abc/edit");
    expect(saved).toHaveAttribute("target", "_blank");
    expect(saved).toHaveAttribute("rel", "noopener noreferrer");
    expect(saved).toHaveTextContent(/Google Doc · /);
    const plain = within(attachments).getByRole("link", { name: /status\.example\.com/ });
    expect(plain).toHaveAttribute("rel", "noopener noreferrer");
    await within(attachments).findByRole("button", { name: /Outline/ });
    // Newest first: the saved link, then the plain link, then the file saved first.
    const rows = within(attachments).getAllByRole("listitem");
    expect(rows.map((row) => row.textContent)).toEqual([
      expect.stringContaining("Guide draft"),
      expect.stringContaining("status.example.com"),
      expect.stringContaining("Outline"),
    ]);
    expect(screen.queryByRole("region", { name: "Links" })).toBeNull();
  });

  it.each([false, true])(
    "groups and deduplicates attachments without losing activity (links=%s)",
    async (includeLink) => {
      const url = "https://git.example.com/org/repo/pull/42";
      const linkUrl = "https://example.test/decisions";
      const event: TicketEvent = {
        id: "event1",
        ticket_id: ticket.id,
        position: 0,
        kind: "output",
        user_id: null,
        session_id: null,
        agent_id: null,
        payload: { type: "pull_request", url },
        created_at: 1000,
      };
      vi.mocked(api.listTicketEvents).mockResolvedValue({
        data: [
          event,
          { ...event, id: "event2", position: 1 },
          ...(includeLink
            ? [{ ...event, id: "link", position: 2, payload: { type: "link", url: linkUrl } }]
            : []),
        ],
        has_more: false,
        last_position: 1,
      });
      renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />,
      );
      const outputs = await screen.findByRole("region", { name: "Pull requests" });
      expect(within(outputs).getAllByRole("link")).toHaveLength(1);
      // A pull request or link URL is never read as a project file, which fetched it cross-origin.
      expect(api.getProjectFile).not.toHaveBeenCalledWith(url);
      expect(api.getProjectFile).not.toHaveBeenCalledWith(linkUrl);
      expect(within(outputs).getByRole("link", { name: /org\/repo #42/ })).toHaveAttribute(
        "href",
        url,
      );
      expect(screen.queryByRole("region", { name: "Outputs" })).toBeNull();
      if (includeLink) {
        const links = screen.getByRole("region", { name: "Attachments" });
        expect(within(links).getAllByRole("link")).toHaveLength(1);
        expect(within(links).getByRole("link")).toHaveAttribute("href", linkUrl);
      } else {
        // With nothing attached yet, Attachments shows only its Add link button.
        const links = screen.getByRole("region", { name: "Attachments" });
        expect(within(links).queryAllByRole("listitem")).toHaveLength(0);
        expect(within(links).getByRole("button", { name: "Add link" })).toBeInTheDocument();
      }
      const activity = await screen.findByRole("region", { name: "Ticket activity" });
      expect(within(activity).getAllByRole("link", { name: "org/repo #42" })).toHaveLength(2);
      expect(screen.queryByLabelText("Output URL")).toBeNull();
      expect(screen.queryByText(/Lead with the outcome/)).toBeNull();
      expect(screen.getByLabelText("Add a comment")).not.toHaveAttribute("aria-describedby");
      fireEvent.change(screen.getByLabelText("Add a comment"), {
        target: { value: "Ready for review" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Attach link" }));
      fireEvent.change(screen.getByLabelText("Output URL"), { target: { value: url } });
      fireEvent.click(screen.getByRole("button", { name: "Comment" }));
      await waitFor(() =>
        expect(api.commentOnTicket).toHaveBeenCalledWith("project", "ticket", {
          text: "Ready for review",
          outputs: [{ type: "pull_request", url }],
        }),
      );
      await waitFor(() => expect(screen.getByLabelText("Add a comment")).toHaveValue(""));
      expect(screen.queryByLabelText("Output URL")).toBeNull();
    },
  );

  it("focuses the comment box when opened to comment, then drops the request", async () => {
    renderBoard(
      <>
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />
        <LocationProbe />
      </>,
      "/?ticket=ticket&compose=1",
    );
    const box = await screen.findByLabelText("Add a comment");
    await waitFor(() => expect(box).toHaveFocus());
    expect(screen.getByRole("status", { name: "Current location" })).toHaveTextContent(
      /^\?ticket=ticket$/,
    );
  });

  it("adds a link or pull request from Attachments without a comment", async () => {
    vi.mocked(api.listTicketEvents).mockResolvedValue({
      data: [],
      has_more: false,
      last_position: -1,
    });
    const savedUrl = `/v1/projects/${"a".repeat(32)}/files/${"d".repeat(32)}/content`;
    vi.mocked(api.saveProjectLink).mockResolvedValue({
      id: "d".repeat(32),
      filename: "Launch thread",
      title: "Launch thread",
      bytes: 0,
      content_type: "text/uri-list",
      created_at: 1000,
      kind: "link",
      link_url: "https://example.slack.com/archives/C01/p1700000000000100",
      ticket_id: ticket.id,
      url: savedUrl,
      in_project: false,
      folder: null,
    });
    vi.mocked(api.addTicketOutputs).mockResolvedValue(ticket);
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const attachments = await screen.findByRole("region", { name: "Attachments" });
    fireEvent.click(within(attachments).getByRole("button", { name: "Add link" }));
    const dialog = await screen.findByRole("dialog", { name: "Add a link" });
    fireEvent.change(within(dialog).getByLabelText("Link"), {
      target: { value: "https://example.slack.com/archives/C01/p1700000000000100" },
    });
    fireEvent.change(within(dialog).getByLabelText("Name"), { target: { value: "Launch thread" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add link" }));
    await waitFor(() =>
      expect(api.addTicketOutputs).toHaveBeenCalledWith("project", "ticket", [
        { type: "artifact", url: savedUrl },
      ]),
    );
    expect(api.saveProjectLink).toHaveBeenCalledWith("project", {
      url: "https://example.slack.com/archives/C01/p1700000000000100",
      title: "Launch thread",
      ticket_id: "ticket",
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // A pull request goes under Pull requests, with its live status, and needs no saved link.
    fireEvent.click(within(attachments).getByRole("button", { name: "Add link" }));
    const again = await screen.findByRole("dialog", { name: "Add a link" });
    fireEvent.change(within(again).getByLabelText("Link"), {
      target: { value: "https://git.example.com/org/repo/pull/42/files" },
    });
    fireEvent.click(within(again).getByRole("button", { name: "Add link" }));
    await waitFor(() =>
      expect(api.addTicketOutputs).toHaveBeenLastCalledWith("project", "ticket", [
        { type: "pull_request", url: "https://git.example.com/org/repo/pull/42/files" },
      ]),
    );
    expect(api.saveProjectLink).toHaveBeenCalledTimes(1);
    // No comment: adding a link answers no ask and wakes no one.
    expect(api.commentOnTicket).not.toHaveBeenCalled();
  });

  it("lets a person's pasted link go to Attachments, but not an agent's", async () => {
    const attachedUrl = "https://status.example.com/incidents/481";
    const comment = (id: string, position: number, text: string, agent: boolean): TicketEvent => ({
      id,
      ticket_id: ticket.id,
      position,
      kind: "comment",
      user_id: "sam",
      session_id: agent ? "worker" : null,
      agent_id: agent ? "agent" : null,
      payload: { text },
      created_at: 1000 + position,
    });
    vi.mocked(api.listTicketEvents).mockImplementation(async (_project, _ticket, _after, kind) =>
      kind === "output"
        ? {
            data: [
              {
                id: "output",
                ticket_id: ticket.id,
                position: 2,
                kind: "output",
                user_id: "sam",
                session_id: null,
                agent_id: null,
                payload: { type: "link", url: attachedUrl },
                created_at: 1003,
              },
            ],
            has_more: false,
            last_position: 2,
          }
        : {
            data: [
              comment(
                "person",
                0,
                `Context: [Design doc](https://docs.example.com/d/1) and ${attachedUrl}`,
                false,
              ),
              comment("agent", 1, "Agent note: [Runbook](https://wiki.example.com/run)", true),
            ],
            has_more: false,
            last_position: 1,
          },
    );
    const savedUrl = `/v1/projects/${"a".repeat(32)}/files/${"e".repeat(32)}/content`;
    vi.mocked(api.saveProjectLink).mockResolvedValue({
      id: "e".repeat(32),
      filename: "Design doc",
      title: "Design doc",
      bytes: 0,
      content_type: "text/uri-list",
      created_at: 1000,
      kind: "link",
      link_url: "https://docs.example.com/d/1",
      ticket_id: ticket.id,
      url: savedUrl,
      in_project: false,
      folder: null,
    });
    vi.mocked(api.addTicketOutputs).mockResolvedValue(ticket);
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const activity = await screen.findByRole("region", { name: "Ticket activity" });
    await within(activity).findByRole("link", { name: "Design doc" });
    // The agent's link gets no action; the already-attached one says so.
    expect(within(activity).getAllByRole("button", { name: "Add to Attachments" })).toHaveLength(1);
    expect(await within(activity).findByRole("button", { name: "In Attachments" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    fireEvent.click(within(activity).getByRole("button", { name: "Add to Attachments" }));
    await waitFor(() =>
      expect(api.addTicketOutputs).toHaveBeenCalledWith("project", "ticket", [
        { type: "artifact", url: savedUrl },
      ]),
    );
    // The link's own text names it in Attachments.
    expect(api.saveProjectLink).toHaveBeenCalledWith("project", {
      url: "https://docs.example.com/d/1",
      title: "Design doc",
      ticket_id: "ticket",
    });
    await waitFor(() =>
      expect(within(activity).getAllByRole("button", { name: "In Attachments" })).toHaveLength(2),
    );
    expect(api.commentOnTicket).not.toHaveBeenCalled();
  });

  it("offers @mentions in a new ticket's description and files them", async () => {
    vi.mocked(projectsApi.listProjectIdentities).mockResolvedValue([
      {
        id: "designer",
        name: "Product Designer",
        builtin: false,
        instructions: "",
      } as ProjectIdentity,
    ]);
    const onCreated = vi.fn();
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="new"
        onClose={vi.fn()}
        onCreated={onCreated}
      />,
    );
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Stories" } });
    const description = screen.getByRole("combobox", { name: /Description/ });
    fireEvent.change(description, { target: { value: "Ask @Prod", selectionStart: 9 } });
    const option = await screen.findByRole("option", { name: /Product Designer/ });
    fireEvent.mouseDown(option);
    expect(description).toHaveValue("Ask @Product Designer ");
    fireEvent.click(screen.getByRole("button", { name: "Create ticket" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalled());
    expect(vi.mocked(api.createTicket).mock.calls.at(-1)?.[1]).toMatchObject({
      description: "Ask @Product Designer ",
    });
  });

  it("assigns a new ticket and reassigns it from the panel without label syntax", async () => {
    const role = (id: string, name: string, builtin = false) =>
      ({ id, name, builtin, instructions: "" }) as ProjectIdentity;
    vi.mocked(projectsApi.listProjectIdentities).mockResolvedValue([
      role("designer", "Designer"),
      role("lead", "Lead", true),
    ]);
    const onCreated = vi.fn();
    const { unmount } = renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="new"
        onClose={vi.fn()}
        onCreated={onCreated}
      />,
    );
    const lead = await screen.findByRole("radio", { name: "Lead (default)" });
    expect(lead).toHaveAttribute("aria-checked", "true");
    fireEvent.click(screen.getByRole("radio", { name: "Designer" }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: "Polish the header" } });
    fireEvent.click(screen.getByRole("button", { name: "Create ticket" }));
    await waitFor(() => expect(onCreated).toHaveBeenCalledWith("ticket"));
    expect(api.createTicket).toHaveBeenCalledWith("project", {
      title: "Polish the header",
      description: "",
      labels: [{ key: "assignee", value: "Designer" }],
    });
    // The next new ticket starts with the Lead again.
    expect(await screen.findByRole("radio", { name: "Lead (default)" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    unmount();

    ticket = { ...ticket, labels: [{ key: "assignee", value: "designer" }] };
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(await screen.findByRole("radio", { name: "Designer" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    fireEvent.click(screen.getByRole("radio", { name: "Lead" }));
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenCalledWith("project", "ticket", {
        remove_labels: ["assignee"],
      }),
    );
  });

  it("edits key/value labels without changing ticket status", async () => {
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(await screen.findByText("Needs response")).toHaveAttribute("title", "approval");
    expect(screen.queryByRole("button", { name: /tags/i })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Edit labels" }));
    expect(screen.getByRole("heading", { name: "Labels" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove label needs-human" }));
    await waitFor(() => expect(screen.queryByText("Needs response")).toBeNull());
    expect(api.updateTicket).toHaveBeenCalledWith("project", "ticket", {
      add_labels: [],
      remove_labels: ["needs-human"],
    });
    fireEvent.change(screen.getByLabelText("Label key"), { target: { value: "area" } });
    fireEvent.change(screen.getByLabelText("Label value"), { target: { value: "board" } });
    fireEvent.click(screen.getByRole("button", { name: "Save label" }));
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenLastCalledWith("project", "ticket", {
        add_labels: [{ key: "area", value: "board" }],
        remove_labels: [],
      }),
    );
    expect(ticket.stage_id).toBe("open");
    // The save is acknowledged, and saving the same values again isn't offered.
    expect(await screen.findByText("Saved area")).toHaveAttribute("role", "status");
    const save = screen.getByRole("button", { name: "Save label" });
    expect(save).toBeDisabled();
    const calls = vi.mocked(api.updateTicket).mock.calls.length;
    fireEvent.submit(save.closest("form") as HTMLFormElement);
    expect(api.updateTicket).toHaveBeenCalledTimes(calls);
    fireEvent.change(screen.getByLabelText("Label value"), { target: { value: "inbox" } });
    expect(save).toBeEnabled();
    expect(screen.queryByText("Saved area")).toBeNull();
  });

  it("renders ticket prose as Markdown and hides empty optional sections", async () => {
    ticket.description = "## Acceptance\n\n- **Readable** descriptions\n- Keep `status` simple";
    ticket.labels = [];
    vi.mocked(api.listTicketEvents).mockImplementation(async (_project, _ticket, _after, kind) => ({
      data: kind
        ? []
        : [
            {
              id: "comment",
              ticket_id: ticket.id,
              position: 0,
              kind: "comment",
              user_id: "local",
              session_id: null,
              agent_id: null,
              payload: { text: "**Reviewed** the result." },
              created_at: 1000,
            },
            {
              id: "imported-result",
              ticket_id: ticket.id,
              position: 1,
              kind: "comment",
              user_id: null,
              session_id: null,
              agent_id: null,
              payload: { text: "### Result\n\n**Delivered** and verified.", imported: true },
              created_at: 1001,
            },
          ],
      has_more: false,
      last_position: 1,
    }));
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(
      await screen.findByRole("heading", { name: "Ship the board", level: 2 }),
    ).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Description", level: 3 })).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Acceptance" })).toBeInTheDocument();
    const emphasized = await Promise.all(
      ["Readable", "Delivered", "Reviewed"].map((word) => screen.findByText(word)),
    );
    for (const element of emphasized) expect(element).toHaveAttribute("data-streamdown", "strong");
    expect(screen.getByText("status")).toHaveProperty("tagName", "CODE");
    expect(screen.getByText("You")).toBeInTheDocument();
    expect(screen.getByText("System")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add labels" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Labels" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Pull requests" })).toBeNull();
    expect(screen.getByRole("heading", { name: "Attachments" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Sessions" })).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Output type" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add plan" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Request review" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Ticket plan" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Human review" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Approve & complete" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Request changes" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Completion summary" })).toBeNull();
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Related tickets" })).toBeNull(),
    );
    expect(screen.queryByRole("button", { name: "Link ticket" })).toBeNull();
  });

  it.each([
    { mobile: false, href: "/c/worker" },
    { mobile: true, href: "/c/worker" },
  ])(
    "uses agent names for activity authors and session titles for linked chats (mobile=$mobile)",
    async ({ mobile, href }) => {
      vi.mocked(useIsMobileViewport).mockReturnValue(mobile);
      const involvement =
        "Stage owner; independently research, build and test the panel, author findings and report evidence.";
      const worker = conversation("worker", {
        title: "Build ticket panel",
        status: "running",
        agent_name: "codex-native-ui",
        harness: "codex-native",
      });
      const coordinator = conversation("orchestrator", {
        title: "Main",
        agent_name: "maestro",
        harness: "claude-native",
      });
      vi.mocked(fetchConversationById).mockImplementation(async (id) =>
        id === "worker" ? worker : coordinator,
      );
      vi.mocked(api.listTicketSessions).mockResolvedValue({
        data: [{ session_id: "worker", created_at: 1000 }],
        has_more: false,
        last_id: "worker",
      });
      const event: TicketEvent = {
        id: "created",
        ticket_id: ticket.id,
        position: 0,
        kind: "created",
        user_id: null,
        session_id: "orchestrator",
        agent_id: "agent-id",
        payload: {},
        created_at: 1000,
      };
      vi.mocked(api.listTicketEvents).mockImplementation(
        async (_project, _ticket, _after, kind) => ({
          data: kind
            ? []
            : [
                event,
                {
                  ...event,
                  id: "linked",
                  position: 1,
                  kind: "updated",
                  payload: {
                    action: "updated",
                    session_id: "worker",
                    involvement,
                  },
                },
                {
                  ...event,
                  id: "labeled",
                  position: 2,
                  kind: "updated",
                  payload: {
                    changes: { labels: [{ key: "research" }] },
                  },
                },
                {
                  ...event,
                  id: "unlinked",
                  position: 5,
                  kind: "updated",
                  payload: {
                    action: "remove",
                    session_id: "worker",
                  },
                },
                {
                  ...event,
                  id: "comment",
                  position: 6,
                  kind: "comment",
                  session_id: "worker",
                  payload: { text: "The panel is ready." },
                },
              ],
          has_more: false,
          last_position: 6,
        }),
      );
      const { client } = renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />,
      );
      const sessions = await screen.findByRole("region", { name: "Team members and sessions" });
      expect(
        await within(sessions).findByRole("link", { name: "Open chat with: Codex" }),
      ).toHaveAttribute("href", href);
      expect(within(sessions).getByRole("img", { name: "Session running" })).toBeInTheDocument();
      expect(within(sessions).getByText("Running")).toBeInTheDocument();
      const activity = screen.getByRole("region", { name: "Ticket activity" });
      expect(await within(activity).findAllByRole("link", { name: "Maestro" })).toHaveLength(4);
      expect(within(activity).getByRole("link", { name: "Codex" })).toHaveAttribute("href", href);
      for (const actor of within(activity).getAllByRole("link", { name: "Maestro" })) {
        expect(actor).toHaveAttribute("href", "/c/orchestrator");
        expect(actor).toHaveAttribute("title", "Main (orchestrator)");
      }
      expect(activity).not.toHaveTextContent("Main");
      expect(activity).toHaveTextContent("updated the role for Build ticket panel");
      expect(activity).toHaveTextContent("updated labels");
      expect(activity).toHaveTextContent("unlinked Build ticket panel");
      expect(activity).not.toHaveTextContent("response contact");
      expect(activity).not.toHaveTextContent("lead session id");
      expect(within(activity).getAllByRole("listitem")).toHaveLength(5);
      // Agent entries show their harness's own icon instead of the generic robot.
      const commentItem = within(activity).getByText("The panel is ready.").closest("li")!;
      await waitFor(() =>
        expect(
          commentItem.querySelector(
            '[data-testid="ticket-session-avatar"] [data-harness-icon="codex"]',
          ),
        ).not.toBeNull(),
      );
      const labelItem = within(activity)
        .getByText(/updated labels/)
        .closest("li")!;
      expect(labelItem.querySelector('[data-testid="ticket-session-avatar"]')).not.toBeNull();
      expect(within(activity).getAllByRole("link", { name: "Build ticket panel" })).toHaveLength(2);
      for (const link of within(activity).getAllByRole("link", { name: "Build ticket panel" })) {
        expect(link).toHaveAttribute("href", href);
      }
      const role = within(activity).getByText(involvement);
      expect(role).toBeVisible();
      expect(role.closest("details")).toBeNull();
      expect(within(activity).queryByText("Agent role")).toBeNull();
      expect(screen.queryByText(/Agent agent-id/)).toBeNull();
      expect(
        vi
          .mocked(fetchConversationById)
          .mock.calls.map(([id]) => id)
          .sort(),
      ).toEqual(["orchestrator", "worker"]);
      act(() =>
        client.setQueryData(["conversation-backfill", "worker"], {
          ...worker,
          pending_elicitations_count: 1,
        }),
      );
      expect(
        await within(sessions).findByRole("link", { name: "Respond to: Codex" }),
      ).toHaveAttribute("href", href);
      expect(within(sessions).queryByText("Needs response")).toBeNull();
      expect(within(sessions).queryByText("Running")).toBeNull();
      act(() =>
        client.setQueryData(["conversation-backfill", "orchestrator"], {
          ...coordinator,
          agent_name: null,
          harness: null,
        }),
      );
      expect(await within(activity).findAllByRole("link", { name: "Agent" })).toHaveLength(4);
      expect(activity).not.toHaveTextContent("Main");
      expect(api.updateTicket).not.toHaveBeenCalled();
    },
  );

  it("keeps session navigation available when metadata cannot be loaded", async () => {
    vi.mocked(fetchConversationById).mockRejectedValue(new Error("Session unavailable"));
    vi.mocked(api.listTicketSessions).mockResolvedValue({
      data: [{ session_id: "worker", created_at: 1000 }],
      has_more: false,
      last_id: "worker",
    });
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const sessions = await screen.findByRole("region", { name: "Team members and sessions" });
    const worker = await within(sessions).findByRole("link", { name: /Session worker/ });
    await waitFor(() => expect(worker).toHaveTextContent("Unavailable"));
    expect(worker).toHaveAttribute("href", "/c/worker");
    expect(screen.queryByText("Idle")).toBeNull();
  });

  it("preserves a failed comment and lets its attachment be removed before retrying", async () => {
    vi.mocked(api.commentOnTicket).mockRejectedValueOnce(new Error("Comment could not be saved"));
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const input = await screen.findByLabelText("Add a comment");
    fireEvent.change(input, { target: { value: "Please review" } });
    fireEvent.click(screen.getByRole("button", { name: "Attach link" }));
    fireEvent.change(screen.getByLabelText("Output URL"), {
      target: { value: "https://example.com/result" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Comment could not be saved");
    expect(input).toHaveValue("Please review");
    expect(screen.getByLabelText("Output URL")).toHaveValue("https://example.com/result");
    fireEvent.click(screen.getByRole("button", { name: "Remove attachment" }));
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    await waitFor(() =>
      expect(api.commentOnTicket).toHaveBeenLastCalledWith("project", "ticket", {
        text: "Please review",
        outputs: [],
      }),
    );
    await waitFor(() => expect(input).toHaveValue(""));
  });

  it("retains title editing and direct moves through the compact stage control", async () => {
    const user = userEvent.setup();
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    await user.click(await screen.findByRole("button", { name: "Edit title" }));
    // The title's Edit edits only the title.
    expect(screen.queryByLabelText("Description (optional)")).toBeNull();
    fireEvent.change(screen.getByLabelText("Title"), {
      target: { value: "Ship a polished board" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(
      await screen.findByRole("heading", { name: "Ship a polished board", level: 2 }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("combobox", { name: "Ticket stage" }));
    await user.click(screen.getByRole("option", { name: "Done" }));
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenLastCalledWith("project", "ticket", { stage_id: "done" }),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(ticket.labels).toEqual([{ key: "needs-human", value: "approval" }]);
  });

  it.each([false, true])(
    "opens activity on its newest page and loads earlier items above it (earlier page fails first=%s)",
    async (failEarlierPage) => {
      ticket.labels = [];
      const event: TicketEvent = {
        id: "comment",
        ticket_id: ticket.id,
        position: 0,
        kind: "comment",
        user_id: "local",
        session_id: null,
        agent_id: null,
        payload: { text: "First update" },
        created_at: 1000,
      };
      let failNext = failEarlierPage;
      vi.mocked(api.listTicketEvents).mockImplementation(
        async (_project, _ticket, _after, kind, before) => {
          if (kind || before === undefined) return { data: [], has_more: false, last_position: -1 };
          if (before === api.TICKET_LATEST_POSITION) {
            return {
              data: [
                { ...event, id: "comment-1", position: 1, payload: { text: "Second update" } },
              ],
              has_more: true,
              last_position: 1,
            };
          }
          if (failNext) {
            failNext = false;
            throw new Error("Activity unavailable");
          }
          return { data: [event], has_more: false, last_position: 0 };
        },
      );
      const { client } = renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />,
      );
      const activity = await screen.findByRole("region", { name: "Ticket activity" });
      // The newest item shows first; the earlier one loads from above the list.
      expect(await within(activity).findByText("Second update")).toBeInTheDocument();
      expect(within(activity).queryByText("First update")).toBeNull();
      const loadEarlier = within(activity).getByRole("button", { name: "Load earlier activity" });
      const list = within(activity).getByRole("list");
      expect(
        loadEarlier.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      // The control is for keyboard and screen-reader users; nothing visible to click.
      expect(loadEarlier).toHaveClass("sr-only");
      expect(within(activity).queryByRole("button", { name: "More activity" })).toBeNull();
      expect(within(activity).queryByRole("button", { name: "Show earlier" })).toBeNull();
      // A person's comment shows their initials circle, not the generic person icon.
      const personAvatar = within(activity)
        .getByText("Second update")
        .closest("li")!
        .querySelector('[data-testid="ticket-person-avatar"]');
      expect(personAvatar).toHaveTextContent("L");
      fireEvent.click(loadEarlier);
      if (failEarlierPage) {
        expect(await within(activity).findByRole("alert")).toHaveTextContent(
          "Couldn't load earlier activity.",
        );
        fireEvent.click(within(activity).getByRole("button", { name: "Retry" }));
      }
      const first = await within(activity).findByText("First update");
      const second = within(activity).getByText("Second update");
      // Time order: the earlier item loads above the newer one.
      expect(first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(within(activity).queryByRole("button", { name: "Load earlier activity" })).toBeNull();
      expect(within(activity).queryByRole("alert")).toBeNull();
      act(() =>
        client.setQueryData(["project-tickets", "project", "ticket", "activity", true], {
          pages: [{ data: [], has_more: false, last_position: -1 }],
          pageParams: [api.TICKET_LATEST_POSITION],
        }),
      );
      await waitFor(() =>
        expect(screen.queryByRole("region", { name: "Ticket activity" })).toBeNull(),
      );
    },
  );

  describe("loading earlier activity on scroll", () => {
    // 70 comments in three pages, newest first: positions 45–69, then 20–44, then 0–19.
    const comment = (position: number): TicketEvent => ({
      id: `comment-${position}`,
      ticket_id: ticket.id,
      position,
      kind: "comment",
      user_id: "local",
      session_id: null,
      agent_id: null,
      payload: { text: `Update ${position}` },
      created_at: 1000 + position,
    });
    const page = (from: number, to: number, hasMore: boolean) => ({
      data: Array.from({ length: to - from + 1 }, (_, index) => comment(from + index)),
      has_more: hasMore,
      last_position: to,
    });
    let visible = true;
    let observers: { callback: IntersectionObserverCallback; target?: Element }[] = [];
    beforeEach(() => {
      ticket.labels = [];
      visible = true;
      observers = [];
      // The top of the list reports whether it's in view a task after it's observed, as browsers do.
      vi.stubGlobal(
        "IntersectionObserver",
        class {
          entry: { callback: IntersectionObserverCallback; target?: Element };
          constructor(callback: IntersectionObserverCallback) {
            this.entry = { callback };
            observers.push(this.entry);
          }
          observe(target: Element) {
            this.entry.target = target;
            setTimeout(() =>
              this.entry.callback(
                [{ isIntersecting: visible, target } as IntersectionObserverEntry],
                this as unknown as IntersectionObserver,
              ),
            );
          }
          disconnect() {
            observers = observers.filter((entry) => entry !== this.entry);
          }
        },
      );
    });
    afterEach(() => {
      vi.unstubAllGlobals();
    });
    const pagesBefore = () =>
      vi
        .mocked(api.listTicketEvents)
        .mock.calls.filter(([, , , kind, before]) => !kind && before !== undefined)
        .map(([, , , , before]) => before);
    const mockPages = (failOnce?: number) => {
      let failing = failOnce;
      vi.mocked(api.listTicketEvents).mockImplementation(
        async (_project, _ticket, _after, kind, before) => {
          if (kind || before === undefined) return { data: [], has_more: false, last_position: -1 };
          if (before === failing) {
            failing = undefined;
            throw new Error("Activity unavailable");
          }
          if (before === api.TICKET_LATEST_POSITION) return page(45, 69, true);
          if (before === 45) return page(20, 44, true);
          return page(0, 19, false);
        },
      );
    };
    const renderPanel = () =>
      renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />,
      );

    it("loads one page by itself, then another each time the reader scrolls, each page once", async () => {
      mockPages();
      renderPanel();
      const activity = await screen.findByRole("region", { name: "Ticket activity" });
      // With the top in view on open, one earlier page loads, and no more until a scroll.
      expect(await within(activity).findByText("Update 20")).toBeInTheDocument();
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 20);
        });
      });
      expect(within(activity).queryByText("Update 19")).toBeNull();
      expect(pagesBefore()).toEqual([api.TICKET_LATEST_POSITION, 45]);
      fireEvent.scroll(window);
      expect(await within(activity).findByText("Update 0")).toBeInTheDocument();
      expect(within(activity).getAllByText(/^Update \d+$/)).toHaveLength(70);
      // Oldest at the top, newest at the bottom next to the composer.
      const [first, last] = [
        within(activity).getByText("Update 0"),
        within(activity).getByText("Update 69"),
      ];
      expect(first.compareDocumentPosition(last) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(pagesBefore()).toEqual([api.TICKET_LATEST_POSITION, 45, 20]);
      // Everything is loaded, so nothing is left to load or to watch.
      expect(within(activity).queryByRole("button", { name: "Load earlier activity" })).toBeNull();
      expect(
        within(activity).queryByRole("button", { name: /More activity|Show earlier/ }),
      ).toBeNull();
      expect(observers).toHaveLength(0);
    });

    it("stops after a failed page and loads the rest on Retry", async () => {
      mockPages(45);
      renderPanel();
      const activity = await screen.findByRole("region", { name: "Ticket activity" });
      const alert = await within(activity).findByRole("alert");
      expect(alert).toHaveTextContent("Couldn't load earlier activity.");
      expect(within(activity).queryByText("Activity unavailable")).toBeNull();
      // No retry loop on its own while the line shows.
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 20);
        });
      });
      expect(pagesBefore()).toEqual([api.TICKET_LATEST_POSITION, 45]);
      fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
      expect(await within(activity).findByText("Update 20")).toBeInTheDocument();
      // The last page waits for the reader to scroll, like any other.
      fireEvent.scroll(window);
      expect(await within(activity).findByText("Update 0")).toBeInTheDocument();
      expect(within(activity).queryByRole("alert")).toBeNull();
      expect(pagesBefore()).toEqual([api.TICKET_LATEST_POSITION, 45, 45, 20]);
    });

    it("loads a page when keyboard focus reaches the hidden control", async () => {
      visible = false;
      mockPages();
      renderPanel();
      const activity = await screen.findByRole("region", { name: "Ticket activity" });
      expect(await within(activity).findByText("Update 69")).toBeInTheDocument();
      expect(pagesBefore()).toEqual([api.TICKET_LATEST_POSITION]);
      act(() => within(activity).getByRole("button", { name: "Load earlier activity" }).focus());
      expect(await within(activity).findByText("Update 20")).toBeInTheDocument();
      expect(within(activity).queryByText("Update 19")).toBeNull();
      expect(pagesBefore()).toEqual([api.TICKET_LATEST_POSITION, 45]);
      // An inline row shows while a page loads, not a button.
      expect(within(activity).queryByText("Loading earlier activity…")).toBeNull();
    });
  });

  it("keeps paging forwards, loading later activity below, on a server that can't read backwards", async () => {
    capabilities.eventsBefore = false;
    ticket.labels = [];
    const event: TicketEvent = {
      id: "comment-0",
      ticket_id: ticket.id,
      position: 0,
      kind: "comment",
      user_id: "local",
      session_id: null,
      agent_id: null,
      payload: { text: "First update" },
      created_at: 1000,
    };
    // An older server ignores `before`, so a newest-first read would loop on the oldest page.
    vi.mocked(api.listTicketEvents).mockImplementation(
      async (_project, _ticket, after, kind, before) => {
        expect(before).toBeUndefined();
        if (kind) return { data: [], has_more: false, last_position: -1 };
        return after === -1
          ? { data: [event], has_more: true, last_position: 0 }
          : {
              data: [
                { ...event, id: "comment-1", position: 1, payload: { text: "Second update" } },
              ],
              has_more: false,
              last_position: 1,
            };
      },
    );
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const activity = await screen.findByRole("region", { name: "Ticket activity" });
    expect(await within(activity).findByText("First update")).toBeInTheDocument();
    expect(
      within(activity).queryByRole("button", { name: /Show earlier|More activity|Load earlier/ }),
    ).toBeNull();
    // Without an observer in the test DOM, the hidden control loads the next page below.
    const more = within(activity).getByRole("button", { name: "Load more activity" });
    expect(more).toHaveClass("sr-only");
    const list = within(activity).getByRole("list");
    expect(list.compareDocumentPosition(more) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    fireEvent.click(more);
    expect(await within(activity).findByText("Second update")).toBeInTheDocument();
    expect(within(activity).getAllByText("First update")).toHaveLength(1);
    expect(within(activity).queryByRole("button", { name: "Load more activity" })).toBeNull();
    expect(api.listTicketEvents).toHaveBeenCalledWith("project", "ticket", 0);
  });

  it("loads earlier activity until an Inbox link's older question is there, then highlights it", async () => {
    ticket.labels = [];
    const event: TicketEvent = {
      id: "question",
      ticket_id: ticket.id,
      position: 0,
      kind: "comment",
      user_id: "local",
      session_id: null,
      agent_id: null,
      payload: { text: "The question" },
      created_at: 1000,
    };
    vi.mocked(api.listTicketEvents).mockImplementation(
      async (_project, _ticket, _after, kind, before) =>
        kind || before === undefined
          ? { data: [], has_more: false, last_position: -1 }
          : before === api.TICKET_LATEST_POSITION
            ? {
                data: [
                  { ...event, id: "newer", position: 1, payload: { text: "Newer note" } },
                  { ...event, id: "newest", position: 2, payload: { text: "Newest note" } },
                ],
                has_more: true,
                last_position: 2,
              }
            : { data: [event], has_more: false, last_position: 0 },
    );
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      "/?ask=0",
    );
    const question = await screen.findByText("The question");
    expect(question.closest("li")).toHaveAttribute("data-ask-highlight", "true");
    expect(screen.getByText("Newer note").closest("li")).not.toHaveAttribute("data-ask-highlight");
    expect(api.listTicketEvents).toHaveBeenCalledWith("project", "ticket", -1, undefined, 1);
  });

  it("surfaces load failures instead of showing an empty board", async () => {
    vi.mocked(api.listTickets).mockRejectedValue(new Error("Board unavailable"));
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    // One alert per open lane; the completed lane starts collapsed to its count.
    await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(3));
    expect(screen.queryByText("No tickets")).toBeNull();
  });

  it("does not call new lifecycle endpoints against an older backend", async () => {
    capabilities.lifecycle = false;
    capabilities.stages = false;
    renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
    const card = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
    // An older server gets the same four default lanes, without asking it for stages.
    const board = screen.getByRole("region", { name: "Shipping ticket board" });
    expect(
      within(board)
        .getAllByRole("region")
        .map((lane) => lane.getAttribute("aria-label")),
    ).toEqual(["Open", "Working", "Review", "Done"]);
    fireEvent.mouseEnter(card);
    expect(api.listRelatedTickets).not.toHaveBeenCalled();
    expect(api.getTicketStages).not.toHaveBeenCalled();
  });

  it("saves the description and renders its acceptance criteria as Markdown", async () => {
    ticket.stage_id = "planning";
    ticket.description = "Approach and acceptance criteria";
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(await screen.findByText("Approach and acceptance criteria")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Edit description" }));
    // The description edits on its own, with the title left as it is.
    expect(screen.queryByLabelText("Title")).toBeNull();
    expect(screen.getByRole("heading", { name: "Ship the board", level: 3 })).toBeInTheDocument();
    expect(screen.getByLabelText("Description (optional)")).toHaveValue(
      "Approach and acceptance criteria",
    );
    fireEvent.change(screen.getByLabelText("Description (optional)"), {
      target: { value: "## Acceptance\n\n- **Readable** UI" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("heading", { name: "Acceptance" })).toBeInTheDocument();
    expect(api.updateTicket).toHaveBeenCalledWith("project", "ticket", {
      description: "## Acceptance\n\n- **Readable** UI",
    });
  });

  it("records feedback as an ordinary comment independently of stages and agent activity", async () => {
    ticket.stage_id = "review";
    ticket.description = "Inspect the existing evidence.";
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    await screen.findByText("Inspect the existing evidence.");
    expect(screen.queryByRole("button", { name: "Request changes" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Approve & complete" })).toBeNull();
    fireEvent.change(screen.getByLabelText("Add a comment"), {
      target: { value: "Increase the contrast" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));
    await waitFor(() =>
      expect(api.commentOnTicket).toHaveBeenLastCalledWith("project", "ticket", {
        text: "Increase the contrast",
        outputs: [],
      }),
    );
    expect(api.updateTicket).not.toHaveBeenCalled();
    expect(ticket.stage_id).toBe("review");
    expect(ticket.description).toBe("Inspect the existing evidence.");
    expect(ticket.labels).toEqual([{ key: "needs-human", value: "approval" }]);
  });

  it("keeps a description draft through fullscreen changes and save failure", async () => {
    ticket.stage_id = "planning";
    ticket.description = "Original description";
    let rejectSave!: (error: Error) => void;
    vi.mocked(api.updateTicket).mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectSave = reject;
        }),
    );
    const onExpandedChange = vi.fn();
    const props = {
      projectName: "Shipping",
      ticketId: "ticket",
      onClose: vi.fn(),
      onCreated: vi.fn(),
      onExpandedChange,
    };
    const { rerender } = renderBoard(<ProjectTicketPanel {...props} />);
    fireEvent.click(await screen.findByRole("button", { name: "Edit description" }));
    fireEvent.change(screen.getByLabelText("Description (optional)"), {
      target: { value: "Keep the draft" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Expand ticket" }));
    expect(onExpandedChange).toHaveBeenLastCalledWith(true);
    rerender(<ProjectTicketPanel {...props} expanded />);
    expect(screen.getByLabelText("Description (optional)")).toHaveValue("Keep the draft");
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(api.updateTicket).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "Restore ticket panel" }));
    expect(onExpandedChange).toHaveBeenLastCalledWith(false);
    rerender(<ProjectTicketPanel {...props} expanded={false} />);
    await act(async () => rejectSave(new Error("Could not save description")));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not save description");
    expect(screen.getByLabelText("Description (optional)")).toHaveValue("Keep the draft");
    expect(ticket.description).toBe("Original description");
  });

  describe("expanded layout", () => {
    let panelWidth = 1200;
    let widthSpy: { mockRestore: () => void } | undefined;
    beforeEach(() => {
      panelWidth = 1200;
      // The test DOM lays nothing out, so give elements a width to measure.
      widthSpy = vi
        .spyOn(HTMLElement.prototype, "clientWidth", "get")
        .mockImplementation(() => panelWidth);
      vi.stubGlobal(
        "ResizeObserver",
        class {
          observe() {}
          disconnect() {}
        },
      );
    });
    afterEach(() => {
      widthSpy?.mockRestore();
      vi.unstubAllGlobals();
    });

    it("moves an expanded ticket's properties to a right-hand column and keeps drafts", async () => {
      ticket.description = "Original description";
      ticket.requested_by = "sam@example.com";
      ticket.labels = [{ key: "kind", value: "ux" }];
      vi.mocked(api.listTicketEvents).mockResolvedValue({
        data: [
          {
            id: "link",
            ticket_id: ticket.id,
            position: 0,
            kind: "output",
            user_id: null,
            session_id: null,
            agent_id: null,
            payload: { type: "link", url: "https://example.test/spec" },
            created_at: 1000,
          },
        ],
        has_more: false,
        last_position: 0,
      });
      const props = {
        projectName: "Shipping",
        ticketId: "ticket",
        onClose: vi.fn(),
        onCreated: vi.fn(),
        onExpandedChange: vi.fn(),
      };
      const { rerender } = renderBoard(<ProjectTicketPanel {...props} />);
      fireEvent.click(await screen.findByRole("button", { name: "Edit description" }));
      fireEvent.change(screen.getByLabelText("Description (optional)"), {
        target: { value: "Keep the draft" },
      });
      fireEvent.change(screen.getByLabelText("Add a comment"), {
        target: { value: "Comment draft" },
      });
      // The side panel keeps one column, however wide it is.
      expect(await screen.findByRole("region", { name: "Attachments" })).toBeInTheDocument();
      expect(screen.queryByRole("complementary", { name: "Ticket properties" })).toBeNull();

      rerender(<ProjectTicketPanel {...props} expanded />);
      const properties = screen.getByRole("complementary", { name: "Ticket properties" });
      expect(screen.getAllByRole("combobox", { name: "Ticket stage" })).toHaveLength(1);
      const meta = within(properties).getByTestId("ticket-panel-meta");
      expect(within(meta).getByRole("combobox", { name: "Ticket stage" })).toBeInTheDocument();
      expect(meta).toHaveTextContent("kind: ux");
      expect(within(meta).getByTestId("ticket-panel-requester")).toHaveTextContent(/sam/i);
      expect(
        within(properties).getByRole("list", { name: "Involved team members and sessions" }),
      ).toBeInTheDocument();
      expect(within(properties).getByRole("region", { name: "Attachments" })).toBeInTheDocument();
      // Reading and replying stay on the left, with their drafts.
      for (const name of ["Description", "Ticket activity"]) {
        expect(screen.getByRole("region", { name })).toBeInTheDocument();
        expect(within(properties).queryByRole("region", { name })).toBeNull();
      }
      expect(screen.getByLabelText("Description (optional)")).toHaveValue("Keep the draft");
      expect(screen.getByLabelText("Add a comment")).toHaveValue("Comment draft");
      expect(properties).not.toContainElement(screen.getByLabelText("Add a comment"));

      rerender(<ProjectTicketPanel {...props} expanded={false} />);
      expect(screen.queryByRole("complementary", { name: "Ticket properties" })).toBeNull();
      expect(
        within(screen.getByTestId("ticket-panel-meta")).getByRole("combobox", {
          name: "Ticket stage",
        }),
      ).toBeInTheDocument();
      expect(screen.getByLabelText("Description (optional)")).toHaveValue("Keep the draft");
    });

    it("lists Stage and Cost on their own rows, with no lines between the columns", async () => {
      // The cost pill reads its own endpoint; answer only that one.
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL) =>
          String(input).endsWith("/tickets/ticket/cost")
            ? new Response(
                JSON.stringify({
                  cost_usd: 7.75,
                  session_count: 1,
                  unpriced_sessions: 0,
                  sessions: [],
                }),
                { status: 200, headers: { "Content-Type": "application/json" } },
              )
            : new Response("{}", { status: 404 }),
        ),
      );
      ticket.stage_id = "done";
      renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
          expanded
          onExpandedChange={vi.fn()}
        />,
      );
      const properties = await screen.findByRole("complementary", { name: "Ticket properties" });
      // The stage picker and Reopen share one row; the cost has its own.
      const stage = within(properties).getByTestId("ticket-panel-stage");
      expect(stage).not.toHaveClass("flex-wrap");
      expect(within(stage).getByRole("combobox", { name: "Ticket stage" })).toHaveClass("min-w-0");
      expect(within(stage).getByRole("button", { name: /Reopen/ })).toBeInTheDocument();
      expect(within(stage).queryByTestId("ticket-cost")).toBeNull();
      const cost = await within(properties).findByTestId("ticket-cost");
      expect(cost).toHaveTextContent("$7.75");
      expect(cost.parentElement?.previousElementSibling).toHaveTextContent(/^Cost$/);
      // Space alone sets the columns and sections apart.
      expect(properties.className).not.toMatch(/\bborder-/);
      expect(properties.querySelector(".border-t")).toBeNull();
      expect(screen.getByLabelText("Add a comment").closest(".max-h-\\[45\\%\\]")).not.toHaveClass(
        "border-t",
      );
    });

    it("leaves out the Cost row when no agent has worked on the ticket", async () => {
      // The server answers with a zero cost and no sessions for a ticket nobody worked on.
      const fetchCost = vi.fn(async (input: RequestInfo | URL) =>
        String(input).endsWith("/tickets/ticket/cost")
          ? new Response(
              JSON.stringify({
                cost_usd: 0,
                session_count: 0,
                unpriced_sessions: 0,
                sessions: [],
              }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            )
          : new Response("{}", { status: 404 }),
      );
      vi.stubGlobal("fetch", fetchCost);
      renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
          expanded
          onExpandedChange={vi.fn()}
        />,
      );
      const properties = await screen.findByRole("complementary", { name: "Ticket properties" });
      // Wait for the cost answer, so the row's absence isn't just the request still loading.
      await waitFor(() =>
        expect(fetchCost.mock.calls.some(([url]) => String(url).endsWith("/cost"))).toBe(true),
      );
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 0);
        });
      });
      expect(within(properties).getByText("Stage")).toBeInTheDocument();
      expect(within(properties).queryByText("Cost")).toBeNull();
    });

    it("keeps one column when an expanded panel is narrow", async () => {
      panelWidth = 880;
      renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
          expanded
          onExpandedChange={vi.fn()}
        />,
      );
      const meta = await screen.findByTestId("ticket-panel-meta");
      expect(within(meta).getByRole("combobox", { name: "Ticket stage" })).toBeInTheDocument();
      expect(screen.queryByRole("complementary", { name: "Ticket properties" })).toBeNull();
    });
  });

  it("reopens a completed ticket and shows follow-ups filed after its final update", async () => {
    ticket.stage_id = "done";
    ticket.final_update = {
      event_id: "final",
      position: 4,
      text: "Shipped the board.",
      user_id: null,
      session_id: null,
      created_at: 2000,
    };
    const earlier: ProjectTicket = {
      ...ticket,
      id: "earlier",
      title: "Older link",
      created_at: 1500,
    };
    const followUp: ProjectTicket = {
      ...ticket,
      id: "followup",
      title: "Clearer restart message",
      stage_id: "in_progress",
      created_at: 2500,
    };
    vi.mocked(api.listRelatedTickets).mockResolvedValue({
      data: [earlier, followUp],
      has_more: false,
      last_id: followUp.id,
    });
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const followUps = await screen.findByRole("region", { name: "Follow-ups" });
    expect(followUps).toHaveTextContent("Follow-up:Clearer restart message");
    expect(followUps).not.toHaveTextContent("Older link");

    fireEvent.click(screen.getByRole("button", { name: /^Reopen/ }));
    await waitFor(() =>
      expect(api.updateTicket).toHaveBeenLastCalledWith("project", "ticket", { stage_id: "open" }),
    );
    // Off the completed stage, neither the Reopen control nor the follow-up banner shows.
    await waitFor(() => expect(screen.queryByRole("button", { name: /^Reopen/ })).toBeNull());
    expect(screen.queryByRole("region", { name: "Follow-ups" })).toBeNull();
  });

  it("shows related tickets read-only with pagination and visible query errors", async () => {
    const peer: ProjectTicket = {
      ...ticket,
      id: "peer",
      title: "Related work",
      stage_id: "in_progress",
    };
    const followup = { ...peer, id: "followup", title: "Follow-up work" };
    vi.mocked(api.listRelatedTickets)
      .mockRejectedValueOnce(new Error("Could not load related tickets"))
      .mockImplementation(async (_project, _ticket, after) => ({
        data: after ? [followup] : [peer],
        has_more: !after,
        last_id: after ? followup.id : peer.id,
      }));
    const { client } = renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const section = await screen.findByRole("region", { name: "Related tickets" });
    expect(await within(section).findByRole("alert")).toHaveTextContent(
      "Could not load related tickets",
    );
    await act(async () =>
      client.refetchQueries({
        queryKey: ["project-tickets", "project", "ticket", "related"],
        exact: true,
      }),
    );
    expect(
      await within(section).findByRole("link", { name: /Related work.*Working/ }),
    ).toHaveAttribute("href", "/?ticket=peer");
    expect(within(section).queryByRole("alert")).toBeNull();
    expect(within(section).queryByRole("button", { name: "Link ticket" })).toBeNull();
    expect(within(section).queryByRole("button", { name: /Unlink/ })).toBeNull();
    fireEvent.click(within(section).getByRole("button", { name: "More related tickets" }));
    expect(
      await within(section).findByRole("link", { name: /Follow-up work.*Working/ }),
    ).toHaveAttribute("href", "/?ticket=followup");
    expect(within(section).getAllByRole("link")).toHaveLength(2);
    expect(within(section).queryByRole("button", { name: "More related tickets" })).toBeNull();
    expect(api.linkRelatedTicket).not.toHaveBeenCalled();
    expect(api.updateTicket).not.toHaveBeenCalled();
  });

  it.each([false, true])(
    "opens a linked planning chat in the normal session view (mobile=%s)",
    async (mobile) => {
      vi.mocked(useIsMobileViewport).mockReturnValue(mobile);
      ticket.stage_id = "planning";
      vi.mocked(fetchConversationById).mockImplementation(async (id) =>
        conversation(id, {
          title: id === "planner" ? "Design the board" : "Shipping orchestrator",
          status: "idle",
        }),
      );
      vi.mocked(api.listTicketSessions).mockResolvedValue({
        data: [{ session_id: "planner", created_at: 1000, involvement: "Planning the approach" }],
        has_more: false,
        last_id: "planner",
      });
      const user = userEvent.setup();
      const onExpandedChange = vi.fn();
      const props = {
        projectName: "Shipping",
        ticketId: "ticket",
        onClose: vi.fn(),
        onCreated: vi.fn(),
        onExpandedChange: mobile ? undefined : onExpandedChange,
      };
      const { rerender } = renderBoard(<ProjectTicketPanel {...props} />);
      const agents = await screen.findByRole("list", {
        name: "Involved team members and sessions",
      });
      const chat = await within(agents).findByRole("link", {
        name: "Open chat with: Design the board",
      });
      expect(screen.queryByText("Your response is needed")).toBeNull();
      expect(screen.queryByRole("region", { name: "Response needed" })).toBeNull();
      expect(screen.getAllByText("Needs response")).toHaveLength(1);
      expect(chat).not.toHaveClass("bg-tag-pink");
      expect(within(agents).queryByRole("link", { name: /^Respond to:/ })).toBeNull();
      expect(chat).not.toHaveTextContent("Needs response");
      expect(chat).toHaveTextContent("Idle");
      expect(within(chat).queryByRole("img", { name: /approval prompt/ })).toBeNull();
      expect(
        vi.mocked(fetchConversationById).mock.calls.filter(([id]) => id === "planner"),
      ).toHaveLength(1);
      fireEvent.change(screen.getByLabelText("Add a comment"), {
        target: { value: "Comment draft" },
      });
      if (!mobile) {
        await user.click(screen.getByRole("button", { name: "Expand ticket" }));
        expect(onExpandedChange).toHaveBeenLastCalledWith(true);
        rerender(<ProjectTicketPanel {...props} expanded />);
      }
      await user.click(chat);
      expect(screen.getByLabelText("Existing session chat")).toHaveTextContent("planner");
      expect(screen.queryByRole("textbox", { name: "Add a comment" })).toBeNull();
      expect(screen.queryByRole("link", { name: "Back to ticket" })).toBeNull();
      expect(projectsApi.createProject).not.toHaveBeenCalled();
    },
  );

  it("lists paginated agents with read-only involvement and keeps chat routing intact", async () => {
    ticket.stage_id = "planning";
    vi.mocked(api.listTicketSessions).mockImplementation(async (_project, _ticket, after) => ({
      data: after
        ? [
            { session_id: "orchestrator", created_at: 1000 },
            { session_id: "reviewer", created_at: 1000, involvement: "Verifying the result" },
          ]
        : [{ session_id: "planner", created_at: 1000, involvement: "Investigating the approach" }],
      has_more: !after,
      last_id: after ? "reviewer" : "planner",
    }));
    vi.mocked(fetchConversationById).mockImplementation(async (id) =>
      conversation(id, {
        title:
          id === "orchestrator"
            ? "Shipping orchestrator"
            : id === "planner"
              ? "Plan the work"
              : "Verify the result",
        agent_name:
          id === "orchestrator"
            ? "maestro"
            : id === "planner"
              ? "claude-native-ui (fork planning)"
              : "codex-native-ui",
        harness:
          id === "orchestrator"
            ? "claude-sdk"
            : id === "planner"
              ? "claude-native"
              : "codex-native",
      }),
    );
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const agents = await screen.findByRole("region", { name: "Team members and sessions" });
    expect(await within(agents).findByText("Investigating the approach")).toBeInTheDocument();
    const planner = await within(agents).findByRole("link", {
      name: "Open chat with: Claude Code",
    });
    expect(planner).toHaveAttribute("href", "/c/planner");
    expect(planner).toHaveAttribute("title", "Plan the work (planner)");
    expect(planner.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "More agents" }));
    const reviewer = await within(agents).findByRole("link", { name: "Open chat with: Codex" });
    expect(reviewer).toHaveAttribute("href", "/c/reviewer");
    expect(reviewer.querySelector('[data-harness-icon="codex"]')).not.toBeNull();
    expect(await within(agents).findByText("Verifying the result")).toBeInTheDocument();
    // The Lead is listed once, by its persona name and avatar rather than its harness.
    expect(within(agents).getAllByRole("link", { name: /Lead/ })).toHaveLength(1);
    expect(
      within(agents)
        .getByRole("link", { name: "Open chat with: Lead" })
        .querySelector('[data-persona="Lead"]'),
    ).not.toBeNull();
    expect(agents).not.toHaveTextContent("claude-native-ui");
    expect(agents).not.toHaveTextContent("codex-native-ui");
    expect(
      within(screen.getByRole("list", { name: "Involved team members and sessions" })).getAllByRole(
        "link",
      ),
    ).toHaveLength(3);
    expect(screen.queryByRole("button", { name: "More agents" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Responsible agent" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Linked sessions" })).toBeNull();
    expect(within(agents).queryByRole("button", { name: "Edit agent involvement" })).toBeNull();
    expect(screen.queryByLabelText("Involvement")).toBeNull();
    expect(api.setTicketSessionInvolvement).not.toHaveBeenCalled();
    expect(api.updateTicket).not.toHaveBeenCalled();
    expect(projectsApi.createProject).not.toHaveBeenCalled();
  });

  it("opens the existing main session directly from an unassigned ticket", async () => {
    vi.mocked(projectsApi.getProject).mockResolvedValue({
      id: "project",
      name: "Shipping",
      orchestrator_session_id: "orchestrator",
    });
    const user = userEvent.setup();
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    await user.click(await screen.findByRole("link", { name: "Open chat with: Lead" }));
    expect(await screen.findByLabelText("Existing session chat")).toHaveTextContent("orchestrator");
    expect(screen.queryByRole("link", { name: "Back to ticket" })).toBeNull();
    expect(projectsApi.createProject).not.toHaveBeenCalled();
  });

  it("keeps agents accessible without the new involvement capability", async () => {
    capabilities.involvement = false;
    vi.mocked(api.listTicketSessions).mockResolvedValue({
      data: [{ session_id: "worker", created_at: 1000 }],
      has_more: false,
      last_id: "worker",
    });
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    expect(
      await screen.findByRole("link", { name: "Open chat with: Session worker" }),
    ).toHaveAttribute("href", "/c/worker");
    expect(screen.queryByRole("button", { name: "Edit agent involvement" })).toBeNull();
    expect(api.setTicketSessionInvolvement).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Response needed" })).toBeNull();
    expect(await screen.findByRole("link", { name: "Open chat with: Lead" })).toHaveAttribute(
      "href",
      "/c/orchestrator",
    );
  });

  it("names whoever raised the ask from the server, without loading earlier activity", async () => {
    ticket.labels = [{ key: "needs-human", value: "Approve the plan" }];
    ticket.waiting_on = {
      reason: "owner",
      responders: ["local"],
      raised_by_user_id: null,
      raised_by_session_id: "worker",
      raised_at: 1000,
      ask_position: 7,
      question: "Approve the plan?",
    };
    vi.mocked(api.listTicketSessions).mockResolvedValue({
      data: [{ session_id: "worker", created_at: 1000, involvement: "Awaiting plan approval" }],
      has_more: false,
      last_id: "worker",
    });
    vi.mocked(fetchConversationById).mockImplementation(async (id) =>
      conversation(id, { title: id === "worker" ? "Plan the work" : "Shipping orchestrator" }),
    );
    vi.mocked(api.listTicketEvents).mockImplementation(
      async (_project, _ticket, _after, kind, before) =>
        kind || before !== api.TICKET_LATEST_POSITION
          ? { data: [], has_more: false, last_position: -1 }
          : {
              data: [
                {
                  id: "latest",
                  ticket_id: ticket.id,
                  position: 7,
                  kind: "comment",
                  user_id: null,
                  session_id: "worker",
                  agent_id: null,
                  payload: { text: "Approve the plan?" },
                  created_at: 1000,
                },
              ],
              has_more: true,
              last_position: 7,
            },
    );
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
    );
    const agents = await screen.findByRole("region", { name: "Team members and sessions" });
    expect(
      await within(agents).findByRole("link", { name: "Respond to: Plan the work" }),
    ).toHaveClass("bg-tag-pink");
    // Only the newest page loaded; older activity waits until the top of the list is near.
    expect(api.listTicketEvents).not.toHaveBeenCalledWith("project", "ticket", -1, undefined, 7);
    expect(screen.getByRole("button", { name: "Load earlier activity" })).toBeInTheDocument();
  });

  it.each(["prompt", "ticket request"])(
    "routes responses to the %s owner without resolving it from a comment or running status",
    async (source) => {
      const prompt = source === "prompt";
      vi.mocked(api.listTicketSessions).mockResolvedValue({
        data: [{ session_id: "worker", created_at: 1000, involvement: "Awaiting plan approval" }],
        has_more: false,
        last_id: "worker",
      });
      vi.mocked(fetchConversationById).mockImplementation(async (id) =>
        conversation(id, {
          title: id === "worker" ? "Plan the work" : "Shipping orchestrator",
          status: id === "worker" ? "running" : "idle",
          pending_elicitations_count: id === "worker" && prompt ? 1 : 0,
        }),
      );
      if (!prompt) {
        const event: TicketEvent = {
          id: "created",
          ticket_id: ticket.id,
          position: 0,
          kind: "created",
          user_id: null,
          session_id: "orchestrator",
          agent_id: null,
          payload: { labels: [] },
          created_at: 1000,
        };
        // Newest first: the latest page holds the request, the earlier page the creation.
        vi.mocked(api.listTicketEvents).mockImplementation(
          async (_project, _ticket, _after, kind, before) =>
            kind || before === undefined
              ? { data: [], has_more: false, last_position: -1 }
              : before === api.TICKET_LATEST_POSITION
                ? {
                    data: [
                      {
                        ...event,
                        id: "response-request",
                        position: 1,
                        kind: "updated",
                        session_id: "worker",
                        payload: { changes: { labels: ticket.labels } },
                      },
                    ],
                    has_more: true,
                    last_position: 1,
                  }
                : { data: [event], has_more: false, last_position: 0 },
        );
      }
      const user = userEvent.setup();
      const { client } = renderBoard(
        <ProjectTicketPanel
          projectName="Shipping"
          ticketId="ticket"
          onClose={vi.fn()}
          onCreated={vi.fn()}
        />,
      );
      const agents = await screen.findByRole("region", { name: "Team members and sessions" });
      const respond = await within(agents).findByRole("link", {
        name: "Respond to: Plan the work",
      });
      expect(respond).toHaveTextContent("Respond");
      expect(respond).toHaveClass("bg-tag-pink");
      expect(respond).not.toHaveTextContent("Needs response");
      if (!prompt) {
        expect(respond).toHaveTextContent("Running");
        expect(api.listTicketEvents).toHaveBeenCalledWith("project", "ticket", -1, undefined, 1);
      }
      expect(within(agents).getByRole("link", { name: "Open chat with: Lead" })).not.toHaveClass(
        "bg-tag-pink",
      );
      fireEvent.change(screen.getByLabelText("Add a comment"), { target: { value: "I approve" } });
      await user.click(screen.getByRole("button", { name: "Comment" }));
      await waitFor(() =>
        expect(api.commentOnTicket).toHaveBeenCalledWith("project", "ticket", {
          text: "I approve",
          outputs: [],
        }),
      );
      expect(
        within(agents).getByRole("link", { name: "Respond to: Plan the work" }),
      ).toHaveTextContent("Respond");
      expect(within(agents).queryByText("Needs response")).toBeNull();
      expect(api.updateTicket).not.toHaveBeenCalled();
      act(() =>
        client.setQueryData(["project-tickets", "project", "ticket"], { ...ticket, labels: [] }),
      );
      const chat = await within(agents).findByRole("link", {
        name: `${prompt ? "Respond to" : "Open chat with"}: Plan the work`,
      });
      if (prompt) expect(chat).toHaveClass("bg-tag-pink");
      else expect(chat).not.toHaveClass("bg-tag-pink");
      await user.click(chat);
      expect(screen.getByLabelText("Existing session chat")).toHaveTextContent("worker");
      expect(projectsApi.createProject).not.toHaveBeenCalled();
    },
  );

  it.each(["hover", "focus"])(
    "tints the source and outlines direct related tickets across paginated results on %s",
    async (interaction) => {
      const first: ProjectTicket = {
        ...ticket,
        id: "first",
        title: "Plan part",
        stage_id: "review",
      };
      const second: ProjectTicket = {
        ...ticket,
        id: "second",
        title: "Done part",
        stage_id: "done",
      };
      const unrelated: ProjectTicket = {
        ...ticket,
        id: "unrelated",
        title: "Other work",
        stage_id: "in_progress",
      };
      vi.mocked(api.listTickets).mockImplementation(async (_project, options) => ({
        data: [ticket, first, second, unrelated].filter(
          (item) => item.stage_id === options?.stage_id,
        ),
        has_more: false,
        last_id: null,
      }));
      vi.mocked(api.listRelatedTickets).mockImplementation(async (_project, _ticket, after) => ({
        data: after ? [second] : [first],
        has_more: !after,
        last_id: after ? "second" : "first",
      }));
      renderBoard(<ProjectTicketBoard projectName="Shipping" selectedTicketId={null} />);
      const source = await screen.findByRole("link", { name: "Open ticket: Ship the board" });
      // The completed lane starts collapsed; open it to see its related ticket.
      fireEvent.click(await screen.findByRole("button", { name: "Expand Done" }));
      const neighbor = await screen.findByRole("link", { name: "Open ticket: Done part" });
      expect(api.listRelatedTickets).not.toHaveBeenCalled();
      expect(source).toHaveClass("hover:bg-primary/5", "focus-visible:bg-primary/5");
      expect(source).not.toHaveAttribute("data-related-highlight");
      if (interaction === "hover") fireEvent.mouseEnter(source);
      else fireEvent.focus(source);
      await waitFor(() => expect(neighbor).toHaveAttribute("data-related-highlight", "true"));
      for (const related of [
        neighbor,
        screen.getByRole("link", { name: "Open ticket: Plan part" }),
      ]) {
        expect(related).toHaveAttribute("data-related-highlight", "true");
        expect(related).toHaveClass("border-muted-foreground/50", "bg-card");
        expect(related).not.toHaveClass("bg-primary/5");
        expect(related).not.toHaveClass("ring-2");
      }
      expect(screen.getByRole("link", { name: "Open ticket: Other work" })).not.toHaveAttribute(
        "data-related-highlight",
      );
      if (interaction === "hover") fireEvent.mouseLeave(source);
      else fireEvent.blur(source);
      await waitFor(() => expect(neighbor).not.toHaveAttribute("data-related-highlight"));
      expect(neighbor).not.toHaveClass("border-muted-foreground/50");
      expect(api.updateTicket).not.toHaveBeenCalled();
    },
  );
});

describe("Legacy project chat panel", () => {
  it.each([
    "?view=chat&ticket=ticket",
    "?ticket=ticket&orchestrator=1",
    "?ticket=ticket&agent=primary",
  ])("redirects the saved main-chat link %s to the normal session", async (entry) => {
    renderBoard(
      <ProjectTicketPanel
        projectName="Shipping"
        ticketId="ticket"
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />,
      entry,
    );
    expect(await screen.findByLabelText("Existing session chat")).toHaveTextContent("orchestrator");
    expect(screen.queryByRole("link", { name: "Back to ticket" })).toBeNull();
    expect(projectsApi.createProject).not.toHaveBeenCalled();
  });

  it("opens the existing session component without creating another session", async () => {
    vi.mocked(projectsApi.getProject).mockResolvedValue({
      id: "project",
      name: "Shipping",
      orchestrator_session_id: "orchestrator",
    });
    renderBoard(<ProjectOrchestratorPanel projectName="Shipping" onClose={vi.fn()} />);
    expect(await screen.findByLabelText("Existing session chat")).toHaveTextContent("orchestrator");
    expect(projectsApi.createProject).not.toHaveBeenCalled();
  });

  it("uses the normal composer when the orchestrator is missing", async () => {
    vi.mocked(projectsApi.getProject).mockResolvedValue({
      id: "project",
      name: "Shipping",
      main_session_id: "old-main",
      main_session_state: "missing",
    });
    renderBoard(<ProjectOrchestratorPanel projectName="Shipping" onClose={vi.fn()} />);
    expect(await screen.findByLabelText("Orchestrator composer")).toBeInTheDocument();
    expect(projectsApi.createProject).not.toHaveBeenCalled();
  });
});
