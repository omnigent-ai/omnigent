// Assignee journeys guard the role filter's lists, counts, exclusions, saved choice, search and older servers.
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { focusManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link, MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  factoryKeys,
  getFactorySettings,
  ticketAssigneeFilterSupported,
  ticketGroupings,
} from "@/lib/factoryApi";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import { serveFactoryHttp } from "@/test/factoryHttp";
import { FactoryTicketBoard } from "./FactoryTicketBoard";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { readSavedTicketFilters, ticketFilterStorageKey } from "./factoryTicketFilters";

const PROJECT = "0123456789abcdef0123456789abcdef";
const VIEWER = "viewer@example.com";
const BASE = `/v1/projects/${PROJECT}`;
const STORAGE = ticketFilterStorageKey(PROJECT, VIEWER);
const BUILDER = "b".repeat(32);
const RETIRED = "c".repeat(32);
const stages = [
  { id: "open", name: "Open" },
  { id: "done", name: "Done", is_complete: true },
];
const roles = [
  { id: BUILDER, name: "Builder", is_lead: false, retired: null },
  { id: "orchestrator", name: "Lead", is_lead: true, retired: null },
  { id: RETIRED, name: "Archivist", is_lead: false, retired: { retired_at: 1, reason: "Done" } },
];
const tickets = stages.flatMap((stage, stageIndex) =>
  ["orchestrator", BUILDER, ""].map((assignee, index) => ({
    id: (stageIndex * 3 + index + 1).toString(16).padStart(32, "0"),
    project_id: PROJECT,
    title: `${stage.name} work ${index + 1}`,
    description: "",
    stage_id: stage.id,
    labels: [],
    related_ids: [],
    requested_by: VIEWER,
    owner_id: VIEWER,
    comment_count: 1,
    last_position: 1,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_000,
    ask: null,
    assignee,
  })),
);

function serve(
  groups: string[],
  override?: (url: URL) => Response | undefined,
): { requests: URL[] } {
  const selected = (url: URL, assignee = url.searchParams.get("assignee")) =>
    tickets.filter((ticket) => assignee === null || ticket.assignee === assignee);
  const counts = (matching: typeof tickets) =>
    stages.map((stage) => ({
      id: stage.id,
      count: matching.filter((ticket) => ticket.stage_id === stage.id).length,
      more: false,
    }));
  const requests = serveFactoryHttp((url) => {
    const reply = override?.(url);
    if (reply) return reply;
    const page = (data: unknown) => Response.json({ data, next_cursor: null });
    if (url.pathname === `${BASE}/factory`)
      return Response.json({
        enabled: true,
        mandate: "",
        stages: { stages },
        permission_level: 3,
        ticket_filters: true,
        ticket_filter_groups: groups,
        ticket_action_filters: { needs: ["you", "input"], unknown_counts: true },
        work_rules: { format: 3, approvals: [], kinds: [{ id: "bug", name: "Defect" }] },
      });
    if (url.pathname === `${BASE}/identities`)
      return Response.json({ data: roles, next_cursor: null, router_identity_id: null });
    if (url.pathname === `${BASE}/tickets/counts`)
      return Response.json({
        group: url.searchParams.get("group"),
        lanes: url.searchParams.getAll("value").map((value) => ({
          value,
          stages: counts(selected(url, value)),
        })),
      });
    if (url.pathname === `${BASE}/tickets/summary`)
      return Response.json({ stages: counts(selected(url, null)) });
    if (url.pathname === `${BASE}/tickets`)
      return Response.json({
        data: selected(url).filter(
          (ticket) => ticket.stage_id === url.searchParams.get("stage_id"),
        ),
        next_cursor: null,
        ...(url.searchParams.has("assignee")
          ? { group: "assignee", value: url.searchParams.get("assignee") }
          : {}),
      });
    if (url.pathname === `${BASE}/tickets/search`)
      return page(
        selected(url, null).map((ticket) => ({
          ...ticket,
          match: { field: "title", snippet: ticket.title, ranges: [] },
        })),
      );
    if (url.pathname === `${BASE}/read-state`) return page([]);
    if (url.pathname === `${BASE}/tickets/owner-candidates`) return page([]);
    if (url.pathname === "/v1/me") return Response.json({ user_id: VIEWER });
    throw new Error(`Unexpected request: ${url.pathname}${url.search}`);
  });
  return { requests };
}

function Location() {
  const location = useLocation();
  return <output data-testid="location">{location.search}</output>;
}

function SettingsBoard() {
  const [search, setSearch] = useState("");
  const settings = useQuery({
    queryKey: factoryKeys.settings(PROJECT),
    queryFn: () => getFactorySettings(PROJECT),
  });
  if (!settings.data) return null;
  return (
    <>
      <input
        aria-label="Test search"
        value={search}
        onChange={(event) => setSearch(event.target.value)}
      />
      <FactoryTicketBoard
        projectId={PROJECT}
        projectName="Synthetic"
        viewerId={VIEWER}
        stages={stages}
        kinds={settings.data.work_rules?.kinds}
        initialStageId="open"
        canEdit={false}
        groupings={ticketGroupings(settings.data)}
        groupingsReported
        assigneeSupported={ticketAssigneeFilterSupported(settings.data)}
        actionFiltersSupported
        betaViews={null}
        viewNavigation={null}
        rulesOpen={false}
        rulesView={null}
        searchQuery={search}
        selectedTicketId={null}
        scrollPaused={false}
      />
    </>
  );
}

function mount(entry = "/board", options: { appDefaults?: boolean } = {}) {
  const client = new QueryClient({
    defaultOptions: {
      queries: options.appDefaults ? { ...APP_QUERY_DEFAULTS, retryDelay: 1 } : { retry: false },
    },
  });
  render(
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <MemoryRouter initialEntries={[entry]}>
          <Link to="/away">Leave</Link>
          <Link to="/board">Return</Link>
          <CardStatusProvider projectId={PROJECT} enabled={false} visible>
            <Routes>
              <Route path="/board" element={<SettingsBoard />} />
              <Route path="/away" element={<p>Away</p>} />
            </Routes>
          </CardStatusProvider>
          <Location />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  return client;
}

const url = () => new URLSearchParams(screen.getByTestId("location").textContent!);

async function openFilters() {
  fireEvent.keyDown(screen.getByRole("button", { name: /^Filter tickets/ }), { key: "ArrowDown" });
  await screen.findByRole("searchbox", { name: "Filter by" });
}
async function closeMenu() {
  fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
}
async function toggleAssignee(option: string) {
  await openFilters();
  fireEvent.click(screen.getByRole("menuitem", { name: /^Assignee/ }));
  fireEvent.click(await screen.findByRole("menuitemcheckbox", { name: option }));
  await closeMenu();
}
async function expectCards(titles: string[]) {
  await waitFor(() =>
    expect(
      screen.getAllByTestId("factory-ticket-card").map((card) => card.textContent),
    ).toHaveLength(titles.length),
  );
  for (const title of titles) expect(screen.getByText(title)).toBeVisible();
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => {
  vi.unstubAllGlobals();
  focusManager.setFocused(undefined);
});

it("narrows the board to a role, then to No role, with its counts and saved choice", async () => {
  const { requests } = serve(["owner", "kind", "assignee"]);
  // A name isn't a role id, so it's dropped on arrival.
  const client = mount("/board?assignee=Builder");
  await waitFor(() => expect(url().has("assignee")).toBe(false));
  await expectCards(tickets.map((ticket) => ticket.title));
  await openFilters();
  fireEvent.click(screen.getByRole("menuitem", { name: /^Assignee/ }));
  // The Lead first, the rest as the server lists them, retired roles marked, then No role.
  expect(
    screen
      .getAllByRole("menuitemcheckbox")
      .map((option) => option.getAttribute("aria-label") ?? option.textContent),
  ).toEqual(["Lead", "Builder", "Archivist (retired)", "No role"]);
  fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Builder" }));
  await closeMenu();
  await expectCards(["Open work 2", "Done work 2"]);
  expect(url().get("assignee")).toBe(BUILDER);
  expect(readSavedTicketFilters(STORAGE).assignee).toBe(BUILDER);
  expect(screen.getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible();
  const counted = requests.filter((request) => request.pathname.endsWith("/counts"));
  expect(counted.map((request) => request.search)).toEqual([`?group=assignee&value=${BUILDER}`]);
  for (const stage of stages)
    expect(
      within(screen.getByRole("region", { name: stage.name })).getByRole("heading"),
    ).toHaveTextContent(`${stage.name}1`);
  // Owner, Kind and grouping don't combine with an assignee yet.
  await openFilters();
  for (const reason of [
    /Clear the Assignee filter to filter by owner/,
    /Clear the Assignee filter to filter by kind/,
  ])
    expect(screen.getByRole("menuitem", { name: reason })).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  fireEvent.keyDown(screen.getByRole("button", { name: /^Group/ }), { key: "ArrowDown" });
  await screen.findByRole("menuitemradio", { name: /Clear the Assignee filter to group by owner/ });
  for (const reason of [
    /Clear the Assignee filter to group by owner/,
    /Clear the Assignee filter to group by kind/,
  ])
    expect(screen.getByRole("menuitemradio", { name: reason })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  await closeMenu();

  await toggleAssignee("No role");
  await expectCards(["Open work 3", "Done work 3"]);
  expect(url().get("assignee")).toBe("");
  await toggleAssignee("No role");
  await expectCards(tickets.map((ticket) => ticket.title));
  expect(url().has("assignee")).toBe(false);
  expect(readSavedTicketFilters(STORAGE).assignee).toBeUndefined();
  client.clear();
});

it.each([
  { roster: "a loaded roster", chosen: "d".repeat(32), label: "Removed role" },
  // A failed read can't show that the role was removed.
  { roster: "a failed roster read", chosen: BUILDER, label: "Chosen role" },
])(
  "keeps a chosen role missing from $roster listed so it can be cleared",
  async ({ chosen, label }) => {
    serve(["owner", "kind", "assignee"], (request) =>
      label === "Chosen role" && request.pathname === `${BASE}/identities`
        ? new Response("unavailable", { status: 500 })
        : undefined,
    );
    const client = mount(`/board?assignee=${chosen}&needs=input`);
    await waitFor(() => expect(screen.getByTestId("factory-ticket-board")).toBeInTheDocument());
    await openFilters();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Assignee/ }));
    const option = await screen.findByRole("menuitemcheckbox", { name: label });
    expect(option).toHaveAttribute("aria-checked", "true");
    fireEvent.click(option);
    await closeMenu();
    await waitFor(() => expect(url().toString()).toBe("needs=input"));
    client.clear();
  },
);

it("restores the saved role on return and sets it aside during search", async () => {
  const { requests } = serve(["owner", "kind", "assignee"]);
  const client = mount();
  await expectCards(tickets.map((ticket) => ticket.title));
  await toggleAssignee("Builder");
  await expectCards(["Open work 2", "Done work 2"]);
  fireEvent.click(screen.getByRole("link", { name: "Leave" }));
  await screen.findByText("Away");
  fireEvent.click(screen.getByRole("link", { name: "Return" }));
  await expectCards(["Open work 2", "Done work 2"]);
  expect(url().get("assignee")).toBe(BUILDER);

  const startSearch = requests.length;
  fireEvent.change(screen.getByRole("textbox", { name: "Test search" }), {
    target: { value: "work" },
  });
  await screen.findAllByTestId("factory-ticket-search-result");
  await openFilters();
  expect(
    screen.getByRole("menuitem", { name: /Clear the search to filter by assignee/ }),
  ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  expect(
    requests.slice(startSearch).filter((request) => request.searchParams.has("assignee")),
  ).toEqual([]);
  expect(url().get("assignee")).toBe(BUILDER);
  expect(readSavedTicketFilters(STORAGE).assignee).toBe(BUILDER);
  fireEvent.change(screen.getByRole("textbox", { name: "Test search" }), { target: { value: "" } });
  await expectCards(["Open work 2", "Done work 2"]);
  client.clear();
});

it("drops the filter where the server can't filter by assignee", async () => {
  const { requests } = serve(["owner", "kind"]);
  localStorage.setItem(STORAGE, JSON.stringify({ owners: [], assignee: BUILDER }));
  const client = mount(`/board?assignee=${BUILDER}&needs=input`);
  await waitFor(() => expect(url().toString()).toBe("needs=input"));
  await waitFor(() => expect(readSavedTicketFilters(STORAGE).assignee).toBeUndefined());
  await openFilters();
  expect(screen.queryByRole("menuitem", { name: /^Assignee/ })).toBeNull();
  await closeMenu();
  expect(requests.filter((request) => request.searchParams.has("assignee"))).toEqual([]);
  expect(requests.filter((request) => request.pathname.endsWith("/identities"))).toEqual([]);
  client.clear();
});

it("refuses a list that ignored the filter and refreshes settings", async () => {
  const { requests } = serve(["owner", "kind", "assignee"], (request) =>
    request.pathname === `${BASE}/tickets` && request.searchParams.has("assignee")
      ? Response.json({ data: [{ ...tickets[0], title: "Unfiltered reply" }], next_cursor: null })
      : undefined,
  );
  const client = mount(`/board?assignee=${BUILDER}`, { appDefaults: true });
  await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(stages.length));
  expect(screen.queryByText("Unfiltered reply")).toBeNull();
  await waitFor(() =>
    expect(requests.filter((request) => request.pathname === `${BASE}/factory`)).toHaveLength(2),
  );
  client.clear();
});
