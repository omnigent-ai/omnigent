import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as kpisApi from "@/lib/projectKpisApi";
import * as statusApi from "@/lib/projectStatusApi";
import type * as telemetryApi from "@/lib/projectTelemetryApi";
import * as itemsApi from "@/lib/projectStatusItemsApi";
import * as projectsApi from "@/lib/projectsApi";
import { draftToDefinition } from "./ProjectKpis";
import { agentRows, landedLinesNote, ProjectSummary } from "./ProjectSummary";

const projects = vi.hoisted(() => ({
  data: [] as { id: string | null; name: string }[],
  isLoading: false,
  error: null as Error | null,
  refetch: vi.fn(),
}));
vi.mock("@/hooks/useConversations", () => ({ useProjects: () => projects }));
const device = vi.hoisted(() => ({ mobile: false }));
vi.mock("@/hooks/useIsMobileViewport", () => ({ useIsMobileViewport: () => device.mobile }));
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof projectsApi>()),
  getProject: vi.fn(),
}));
vi.mock("@/lib/projectStatusApi", async (importOriginal) => ({
  ...(await importOriginal<typeof statusApi>()),
  getProjectStatusSummary: vi.fn(),
}));
vi.mock("@/lib/projectStatusItemsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof itemsApi>()),
  getProjectStatusItems: vi.fn(),
}));
// The Insights section loads its own numbers; these tests cover the rest of the Summary.
vi.mock("@/lib/projectTelemetryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof telemetryApi>()),
  getProjectTelemetry: vi.fn(async () => ({
    object: "project.telemetry",
    project_id: "project",
    project_name: "Shipping",
    window: "7d",
    since_day_utc: null,
    today_utc: "2026-03-10",
    work_start: {
      sessions_started_by_people: 0,
      tickets_filed_directly: 0,
      tickets_filed_from_a_chat: 0,
      tickets_filed_by_agents: 0,
      people: { session_first: 0, ticket_first: 0, both: 0 },
    },
    role_interaction: {
      messages_to_lead: null,
      messages_to_roles: null,
      people_messaging_roles: null,
      side_chats_opened: 0,
      side_chats_with_roles: 0,
      ticket_comments_by_people: 0,
      people_ticket_only: null,
    },
    team_building: {
      roles: 0,
      roles_created_by_lead: 0,
      roles_created_by_hand: 0,
      roles_created_in_window: 0,
      roles_created_in_window_by_lead: 0,
      roles_edited_after_creation: 0,
      median_hours_to_last_role_edit: null,
    },
    throughput: {
      tickets_shipped: 0,
      merged_prs: 0,
      rework_tickets: 0,
      time_to_merged_median_hours: null,
      spend_usd: 0,
      review_rounds_per_shipped_ticket: null,
      stalled_tickets: 0,
    },
    people: null,
  })),
}));
vi.mock("@/lib/projectKpisApi", async (importOriginal) => ({
  ...(await importOriginal<typeof kpisApi>()),
  getProjectKpis: vi.fn(),
  setProjectKpis: vi.fn(),
}));

function summary(
  overrides: Partial<statusApi.ProjectStatusSummary> = {},
): statusApi.ProjectStatusSummary {
  return {
    object: "project.status_summary",
    project_id: "project",
    window: "7d",
    time_zone: "UTC",
    today_utc: "2026-03-10",
    since_day_utc: "2026-03-04",
    generated_at: 1,
    totals: {
      tickets_done: 3,
      prs_merged: null,
      spend_cents: 1234,
      cost_per_merged_pr_cents: null,
      members: 1,
    },
    members: [],
    sources: { spend: "available", prs_merged: "unavailable" },
    ...overrides,
  };
}

const DAYS = [0, 1, 2, 0, 3, 1, 2, 1].map((value, index) => ({
  day_utc: `2026-03-${String(index + 3).padStart(2, "0")}`,
  value,
}));

function kpi(overrides: Partial<kpisApi.ProjectKpiValue>): kpisApi.ProjectKpiValue {
  return {
    position: 0,
    name: "Shipped",
    metric: "tickets_shipped",
    why: "Throughput.",
    target: 5,
    direction: "at_least",
    not_measured_reason: null,
    metric_label: "Tickets shipped",
    unit: "count",
    value: 10,
    sample_size: null,
    status: "met",
    trend: {
      since_day_utc: "2026-03-03",
      until_day_utc: "2026-03-09",
      days: DAYS,
      last_7_days: 9,
      last_7_days_sample_size: null,
      today: 1,
      status: "met",
    },
    ...overrides,
  };
}

function kpis(overrides: Partial<kpisApi.ProjectKpis> = {}): kpisApi.ProjectKpis {
  return {
    object: "project.kpis",
    project_id: "project",
    window: "7d",
    today_utc: "2026-03-10",
    since_day_utc: "2026-03-04",
    generated_at: 1,
    revision: 0,
    updated_at: null,
    updated_by_user_id: null,
    updated_by_session_id: null,
    can_edit: true,
    kpis: [],
    metrics: [
      { id: "tickets_shipped", label: "Tickets shipped", unit: "count", description: "" },
      { id: "spend_usd", label: "Spend", unit: "usd", description: "" },
    ],
    ...overrides,
  };
}

const clients: QueryClient[] = [];
function renderSummary(section = "status") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  clients.push(client);
  render(<ProjectSummary projectName="Shipping" />, {
    wrapper: ({ children }) => (
      <MemoryRouter initialEntries={[`/?tab=summary&section=${section}`]}>
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      </MemoryRouter>
    ),
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  device.mobile = false;
  projects.data = [{ id: "project", name: "Shipping" }];
  projects.isLoading = false;
  projects.error = null;
  vi.mocked(projectsApi.getProject).mockResolvedValue({ id: "project", name: "Shipping" });
  vi.mocked(statusApi.getProjectStatusSummary).mockResolvedValue(summary());
  vi.mocked(kpisApi.getProjectKpis).mockResolvedValue(kpis());
});

afterEach(() => {
  cleanup();
  for (const client of clients.splice(0)) client.clear();
});

describe("ProjectSummary", () => {
  it("mounts only the selected section and keeps the picked window across sections", async () => {
    renderSummary();
    const nav = within(screen.getByRole("navigation", { name: "Summary sections" }));
    expect(await screen.findByRole("region", { name: "Headline numbers" })).toBeTruthy();
    expect(screen.queryByRole("region", { name: "KPIs" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Agents" })).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "30 days" }));
    await userEvent.click(nav.getByRole("link", { name: "Agents" }));
    expect(screen.queryByRole("region", { name: "Headline numbers" })).toBeNull();
    expect(screen.getByRole("region", { name: "Agents" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "30 days" })).toHaveAttribute("aria-pressed", "true");

    // A window picked in Agents drives the data and carries back to Highlights.
    await userEvent.click(screen.getByRole("button", { name: "All time" }));
    expect(statusApi.getProjectStatusSummary).toHaveBeenLastCalledWith(
      "project",
      "all",
      expect.anything(),
    );
    await userEvent.click(nav.getByRole("link", { name: "Highlights" }));
    expect(await screen.findByRole("region", { name: "Headline numbers" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "All time" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("shows a spinner while loading and a retry on error", async () => {
    let fail: (error: Error) => void = () => {};
    vi.mocked(statusApi.getProjectStatusSummary).mockReturnValue(
      new Promise((_, reject) => {
        fail = reject;
      }),
    );
    renderSummary();
    expect(screen.getByLabelText("Loading summary")).toBeTruthy();
    fail(new Error("Server is down"));
    expect(await screen.findByText("Server is down")).toBeTruthy();
    vi.mocked(statusApi.getProjectStatusSummary).mockResolvedValue(summary());
    await userEvent.click(screen.getAllByRole("button", { name: "Try again" })[0]);
    expect(await screen.findByText("$12.34")).toBeTruthy();
  });

  it("waits quietly through a restart and shows a real failure in soft red", async () => {
    vi.mocked(statusApi.getProjectStatusSummary).mockRejectedValue(
      new TypeError("Failed to fetch"),
    );
    renderSummary();
    expect(await screen.findByText("Waiting for Omnigent to come back…")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    cleanup();
    vi.mocked(statusApi.getProjectStatusSummary).mockRejectedValue(new Error("Server is down"));
    renderSummary();
    expect((await screen.findByRole("alert")).dataset.tone).toBe("error");
  });

  it("keeps loaded numbers on screen when a refetch hits a restart", async () => {
    renderSummary();
    expect(await screen.findByText("$12.34")).toBeTruthy();
    vi.mocked(statusApi.getProjectStatusSummary).mockRejectedValue(
      new TypeError("Failed to fetch"),
    );
    await clients.at(-1)!.refetchQueries();
    expect(screen.getByText("$12.34")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText("Waiting for Omnigent to come back…")).toBeNull();
  });

  it("shows a dash for a metric without a source instead of zero", async () => {
    renderSummary();
    const headline = await screen.findByRole("region", { name: "Headline numbers" });
    expect(await within(headline).findByText("—")).toBeTruthy();
  });

  it("fits the Status tiles to the Summary's own width, as when a side chat narrows it", async () => {
    const member = (key: string, kind: "human" | "identity", name: string) => ({
      key,
      kind,
      name,
      user_id: kind === "human" ? `${key}@example.com` : null,
      identity_id: kind === "identity" ? key : null,
      tickets_done: 0,
      prs_merged: null,
      spend_cents: null,
      cost_per_merged_pr_cents: null,
    });
    vi.mocked(statusApi.getProjectStatusSummary).mockResolvedValue(
      summary({
        members: [
          member("ann", "human", "Ann"),
          member("lead", "identity", "Lead"),
          member("docs", "identity", "Docs Writer"),
        ],
      }),
    );
    renderSummary();
    const headline = await screen.findByRole("region", { name: "Headline numbers" });
    const grid = await within(headline).findByTestId("status-numbers");
    // Columns follow the Summary's container, not the window.
    expect(grid.closest('[class~="@container/scorecards"]')).toBe(headline);
    expect(grid).toHaveClass("grid-cols-1", "@min-[48rem]/scorecards:grid-cols-4");
    expect(grid.className).not.toMatch(/(^| )sm:grid-cols/);
    // The Team tile stacks its counts, so they never run into the next tile.
    const team = within(headline).getByTestId("team-value");
    expect(team).toHaveClass("flex-col");
    expect(team).toHaveTextContent("1 person2 team members");
  });

  it("shows changes landed only once the project has landed a commit", async () => {
    renderSummary();
    const headline = await screen.findByRole("region", { name: "Headline numbers" });
    await within(headline).findByText("Tickets done");
    expect(within(headline).queryByText("Changes landed")).toBeNull();
    cleanup();
    const base = summary();
    vi.mocked(statusApi.getProjectStatusSummary).mockResolvedValue(
      summary({
        totals: { ...base.totals, prs_merged: 0, changes_landed: 7 },
        sources: { spend: "available", prs_merged: "available" },
      }),
    );
    renderSummary();
    const landed = await screen.findByRole("region", { name: "Headline numbers" });
    expect(
      await within(landed).findByRole("button", {
        name: "Changes landed: 7. Show the items behind it",
      }),
    ).toBeTruthy();
    expect(within(landed).queryByText("No finished ticket links a pull request")).toBeNull();
  });

  it("offers the owner to add KPIs when none are set", async () => {
    renderSummary("kpis");
    expect(await screen.findByText(/No KPIs yet. Add 3 or 4/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add" })).toBeTruthy();
  });

  it("renders one tile per KPI with its 7-day value, today, target and state", async () => {
    vi.mocked(kpisApi.getProjectKpis).mockResolvedValue(
      kpis({
        revision: 2,
        updated_at: 1,
        updated_by_user_id: "owner@example.com",
        can_edit: false,
        kpis: [
          kpi({}),
          kpi({
            position: 1,
            name: "Lead time",
            metric: "time_to_merged_median_hours",
            unit: "hours",
            target: 24,
            direction: "at_most",
            trend: {
              ...kpi({}).trend!,
              last_7_days: 30.5,
              last_7_days_sample_size: 18,
              today: null,
              status: "missed",
            },
          }),
          kpi({
            position: 2,
            name: "NPS",
            metric: "none",
            target: null,
            direction: null,
            unit: null,
            not_measured_reason: "No survey yet.",
            trend: null,
            status: "not_measured",
          }),
        ],
      }),
    );
    renderSummary("kpis");
    const tiles = await screen.findAllByTestId("project-kpi-tile");
    expect(tiles).toHaveLength(3);
    const [shipped, leadTime, nps] = tiles;
    expect(within(shipped).getByText("On target")).toBeTruthy();
    expect(within(shipped).getByText("Target: at least 5")).toBeTruthy();
    expect(within(shipped).getByText("9")).toBeTruthy();
    const bars = within(shipped).getByTestId("project-kpi-bars");
    expect(bars.children).toHaveLength(8);
    // The days share one Tab stop; the arrow keys and End move between them.
    expect([...bars.querySelectorAll("[tabindex='0']")]).toEqual([bars.children[0]]);
    const day = bars.querySelector("button")!;
    fireEvent.focus(day);
    expect((await screen.findByRole("tooltip")).textContent).toContain("Completed day");
    fireEvent.blur(day);
    act(() => day.focus());
    fireEvent.keyDown(day, { key: "ArrowRight" });
    expect(document.activeElement).toBe(bars.children[1]);
    fireEvent.keyDown(document.activeElement!, { key: "End" });
    expect(document.activeElement).toBe(bars.children[7]);
    act(() => (document.activeElement as HTMLElement).blur());
    expect(within(leadTime).getByText("Off target")).toBeTruthy();
    expect(within(leadTime).getByText("30.5 h")).toBeTruthy();
    expect(within(leadTime).getByText("Last 7 days, from 18 tickets")).toBeTruthy();
    expect(within(leadTime).getByText("Target: at most 24 h")).toBeTruthy();
    expect(within(nps).getByText("No survey yet.")).toBeTruthy();
    expect(screen.getByTestId("project-kpi-footer").textContent).toContain(
      "Set by owner@example.com",
    );
    // Members read KPIs but can't edit them.
    const section = screen.getByRole("region", { name: "KPIs" });
    expect(within(section).queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("saves the owner's edit against the revision it started from", async () => {
    const current = kpis({ revision: 3, updated_at: 1, kpis: [kpi({})] });
    vi.mocked(kpisApi.getProjectKpis).mockResolvedValue(current);
    vi.mocked(kpisApi.setProjectKpis).mockResolvedValue({ ...current, revision: 4 });
    renderSummary("kpis");
    await userEvent.click(await screen.findByRole("button", { name: "Edit" }));
    const target = await screen.findByLabelText("KPI 1 target");
    await userEvent.clear(target);
    await userEvent.type(target, "8");
    await userEvent.click(screen.getByTestId("project-kpis-save"));
    expect(kpisApi.setProjectKpis).toHaveBeenCalledWith(
      "project",
      [
        {
          name: "Shipped",
          metric: "tickets_shipped",
          why: "Throughput.",
          target: 8,
          direction: "at_least",
        },
      ],
      3,
      "7d",
      // The project's own set, not a role's.
      undefined,
    );
  });
});

describe("drill-down", () => {
  const items: itemsApi.ProjectStatusItems = {
    object: "project.status_items",
    project_id: "project",
    metric: "tickets_shipped",
    unit: "count",
    range: "7d",
    member: "user:owner@example.com",
    since_day_utc: "2026-03-04",
    today_utc: "2026-03-10",
    available: true,
    total: 1,
    sample_size: null,
    days: [{ day_utc: "2026-03-10", value: 1, items: 1 }],
    items: [
      {
        day_utc: "2026-03-10",
        at: 1,
        kind: "ticket",
        id: "ticket-a",
        title: "Ship it",
        url: null,
        member: "user:owner@example.com",
        value: null,
        counted_in_total: true,
      },
    ],
    excluded: [
      {
        day_utc: "2026-03-09",
        at: 2,
        kind: "ticket",
        id: "ticket-b",
        title: "Imported",
        url: null,
        member: "user:owner@example.com",
        value: null,
        counted_in_total: true,
        reason: "Created in a completed stage, never moved into it",
      },
    ],
    truncated: false,
  };

  it("opens the items behind a member's cell, with what's left out and why", async () => {
    vi.mocked(statusApi.getProjectStatusSummary).mockResolvedValue(
      summary({
        members: [
          {
            key: "user:owner@example.com",
            kind: "human",
            name: "Owner",
            user_id: "owner@example.com",
            identity_id: null,
            tickets_done: 1,
            prs_merged: null,
            spend_cents: 0,
            cost_per_merged_pr_cents: null,
          },
        ],
      }),
    );
    vi.mocked(itemsApi.getProjectStatusItems).mockResolvedValue(items);
    renderSummary("agents");
    await userEvent.click(
      await screen.findByRole("button", {
        name: "Tickets serviced by Owner: show the items behind it",
      }),
    );
    const dialog = await screen.findByTestId("project-status-items");
    expect(itemsApi.getProjectStatusItems).toHaveBeenCalledWith(
      "project",
      expect.objectContaining({
        metric: "tickets_shipped",
        range: "7d",
        member: "user:owner@example.com",
      }),
      expect.anything(),
    );
    expect(within(dialog).getByText("Tickets serviced for Owner")).toBeTruthy();
    expect(within(dialog).getByRole("link", { name: "Ship it" }).getAttribute("href")).toContain(
      "ticket=ticket-a",
    );
    const [left] = within(dialog).getAllByTestId("project-status-excluded-row");
    expect(
      within(left).getByText("Created in a completed stage, never moved into it"),
    ).toBeTruthy();
  });

  it("shows agents and the items behind them as cards on a phone", async () => {
    device.mobile = true;
    vi.mocked(statusApi.getProjectStatusSummary).mockResolvedValue(
      summary({
        members: [
          {
            key: "identity:runtime",
            kind: "identity",
            name: "Runtime Reliability Engineer",
            user_id: null,
            identity_id: "runtime",
            tickets_done: 1,
            prs_merged: 2,
            spend_cents: 150,
            cost_per_merged_pr_cents: 75,
          },
        ],
      }),
    );
    vi.mocked(itemsApi.getProjectStatusItems).mockResolvedValue({
      ...items,
      member: "identity:runtime",
      items: [{ ...items.items[0], title: "Add a regression test for the resume timeout path" }],
    });
    renderSummary("agents");
    const card = await screen.findByTestId("agent-card");
    // The name has its own line; its figures sit below, and nothing is a table.
    expect(within(card).getByText("Runtime Reliability Engineer")).toBeTruthy();
    expect(card).toHaveTextContent("1 ticket· 2 PRs merged· $1.50 spent· $0.75 per merged PR");
    expect(screen.getByTestId("agents-total")).toHaveTextContent("Total3 tickets· $12.34 spent");
    expect(screen.queryByRole("table")).toBeNull();

    await userEvent.click(
      within(card).getByRole("button", {
        name: "Tickets serviced by Runtime Reliability Engineer: show the items behind it",
      }),
    );
    const dialog = await screen.findByTestId("project-status-items");
    const [row] = within(dialog).getAllByTestId("project-status-item-row");
    expect(row.tagName).toBe("LI");
    expect(
      within(row).getByRole("link", { name: "Add a regression test for the resume timeout path" }),
    ).toBeTruthy();
    const [left] = within(dialog).getAllByTestId("project-status-excluded-row");
    expect(left).toHaveTextContent("Created in a completed stage, never moved into it");
    expect(within(dialog).queryByRole("table")).toBeNull();
  });

  it("splits agents from people and drills into a person's submitted tickets", async () => {
    const human = (name: string, submitted: number, spend: number) => ({
      key: `user:${name.toLowerCase()}@example.com`,
      kind: "human" as const,
      name,
      user_id: `${name.toLowerCase()}@example.com`,
      identity_id: null,
      tickets_done: 0,
      tickets_submitted: submitted,
      prs_merged: null,
      spend_cents: spend,
      cost_per_merged_pr_cents: null,
    });
    vi.mocked(statusApi.getProjectStatusSummary).mockResolvedValue(
      summary({
        members: [
          human("Owner", 1, 250),
          human("Member", 2, 0),
          {
            key: "identity:lead",
            kind: "identity",
            name: "Lead",
            user_id: null,
            identity_id: "lead",
            tickets_done: 3,
            tickets_submitted: 0,
            prs_merged: null,
            spend_cents: 400,
            cost_per_merged_pr_cents: null,
          },
        ],
      }),
    );
    vi.mocked(itemsApi.getProjectStatusItems).mockResolvedValue(items);
    renderSummary("agents");
    const agents = await screen.findByRole("region", { name: "Agents" });
    // The owner's own chats spent money, so they count; the member did no agent work.
    expect(await within(agents).findByText("Lead")).toBeTruthy();
    expect(within(agents).getByText("Owner")).toBeTruthy();
    expect(within(agents).queryByText("Member")).toBeNull();
    await userEvent.click(screen.getByRole("link", { name: "Tickets created" }));
    expect(screen.queryByRole("region", { name: "Agents" })).toBeNull();
    const people = screen.getByRole("region", { name: "Tickets created" });
    const names = within(people)
      .getAllByRole("rowheader")
      .map((cell) => cell.textContent);
    expect(names[0]).toContain("Member");
    expect(within(people).queryByText("Lead")).toBeNull();
    await userEvent.click(
      within(people).getByRole("button", {
        name: "Tickets submitted by Member: show the items behind it",
      }),
    );
    await screen.findByTestId("project-status-items");
    expect(itemsApi.getProjectStatusItems).toHaveBeenCalledWith(
      "project",
      expect.objectContaining({
        metric: "tickets_submitted",
        range: "7d",
        member: "user:member@example.com",
      }),
      expect.anything(),
    );
  });

  it("opens a KPI tile's items over the tile's 8 days", async () => {
    vi.mocked(kpisApi.getProjectKpis).mockResolvedValue(
      kpis({ revision: 1, updated_at: 1, kpis: [kpi({})] }),
    );
    vi.mocked(itemsApi.getProjectStatusItems).mockResolvedValue({ ...items, range: "trend" });
    renderSummary("kpis");
    await userEvent.click(await screen.findByRole("button", { name: "See the items" }));
    await screen.findByTestId("project-status-items");
    expect(itemsApi.getProjectStatusItems).toHaveBeenCalledWith(
      "project",
      expect.objectContaining({ metric: "tickets_shipped", range: "trend" }),
      expect.anything(),
    );
  });
});

describe("draftToDefinition", () => {
  const base = {
    name: "N",
    metric: "spend_usd" as const,
    why: "W",
    target: "5",
    direction: "at_most" as const,
    reason: "",
  };
  it("names the first problem to fix", () => {
    expect(draftToDefinition({ ...base, name: " " })).toBe("Give every KPI a name.");
    expect(draftToDefinition({ ...base, target: "" })).toMatch(/target of zero or more/);
    expect(draftToDefinition({ ...base, metric: "none" })).toMatch(/isn't measured yet/);
  });
  it("sends a measured KPI's target and an unmeasured one's reason", () => {
    expect(draftToDefinition(base)).toEqual({
      name: "N",
      metric: "spend_usd",
      why: "W",
      target: 5,
      direction: "at_most",
    });
    expect(draftToDefinition({ ...base, metric: "none", reason: "Later." })).toEqual({
      name: "N",
      metric: "none",
      why: "W",
      not_measured_reason: "Later.",
    });
  });
});

describe("landedLinesNote", () => {
  const base = {
    changes_landed: 4,
    changes_landed_lines_added: 120,
    changes_landed_lines_removed: 30,
  };

  it("says how big the landed changes were, and how many it covers", () => {
    const totals = summary().totals;
    expect(landedLinesNote({ ...totals, ...base, changes_landed_lines_counted: 4 })).toBe(
      "+120 / −30 lines",
    );
    expect(landedLinesNote({ ...totals, ...base, changes_landed_lines_counted: 3 })).toBe(
      "+120 / −30 lines, 3 of 4 counted",
    );
    expect(
      landedLinesNote({ ...totals, ...base, changes_landed_lines_counted: 0 }),
    ).toBeUndefined();
  });
});

describe("agentRows", () => {
  it("keeps a person's own chats once landed lines are credited to them", () => {
    const quiet: statusApi.ProjectStatusMember = {
      key: "user:ann@example.com",
      kind: "human",
      name: "ann@example.com",
      user_id: "ann@example.com",
      identity_id: null,
      tickets_done: 0,
      prs_merged: 0,
      spend_cents: 0,
      cost_per_merged_pr_cents: null,
    };
    expect(agentRows([quiet])).toEqual([]);
    expect(agentRows([{ ...quiet, lines_added: 12, lines_removed: 0 }])).toHaveLength(1);
  });
});
