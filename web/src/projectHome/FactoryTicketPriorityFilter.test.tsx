// Guard stage queries, remembered navigation and mixed-server refusal at the HTTP boundary.
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { serveFactoryHttp } from "@/test/factoryHttp";
import { FactoryTicketBoard } from "./FactoryTicketBoard";
import { FactoryTicketPanel } from "./FactoryTicketPanel";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { readSavedTicketFilters, ticketFilterStorageKey } from "./factoryTicketFilters";

const PROJECT = "0123456789abcdef0123456789abcdef";
const VIEWER = "viewer@example.com";
const BASE = `/v1/projects/${PROJECT}`;
const STORAGE = ticketFilterStorageKey(PROJECT, VIEWER);
const stages = [
  { id: "open", name: "Open" },
  { id: "done", name: "Done", is_complete: true },
];
const rows = stages.flatMap((stage, s) =>
  [0, 1, 2, 3, 4].map((priority) => ({
    id: (s * 5 + priority + 1).toString(16).padStart(32, "0"),
    project_id: PROJECT,
    title: `${stage.name} work ${priority}`,
    description: "",
    stage_id: stage.id,
    priority,
    labels: priority % 2 ? [{ key: "needs-human", value: `@${VIEWER} Choose an option` }] : [],
    related_ids: [],
    requested_by: VIEWER,
    owner_id: VIEWER,
    comment_count: 1,
    last_position: 1,
    created_at: 1700000000,
    updated_at: 1700000000,
    ask:
      priority % 2
        ? {
            reason: "question",
            question: "Choose an option",
            responders: [VIEWER],
            raised_by_user_id: "author@example.com",
          }
        : null,
  })),
);
function serve(
  omitEcho?: string,
  reply = (_url: URL, response: Response): Response | Promise<Response> => response,
) {
  const seen = new Set<string>();
  const answer = (url: URL) => {
    const levels = url.searchParams.getAll("priority").map(Number);
    const selected = rows.filter(
      (row) =>
        (!levels.length || levels.includes(row.priority)) &&
        (!url.searchParams.has("needs") || row.ask !== null),
    );
    const echo =
      levels.length && !url.pathname.endsWith(omitEcho ?? "unused")
        ? { applied_priorities: [...new Set(levels)].toSorted() }
        : {};
    const page = (data: unknown) => Response.json({ data, next_cursor: null, ...echo });
    const counts = (matching = selected) =>
      stages.map((stage) => ({
        id: stage.id,
        count: matching.filter((row) => row.stage_id === stage.id).length,
        more: false,
      }));
    if (url.pathname === `${BASE}/tickets/summary`)
      return Response.json({ stages: counts(), ...echo });
    if (url.pathname === `${BASE}/tickets/counts` && !url.searchParams.has("group"))
      return Response.json({ stages: counts(), ...echo });
    if (url.pathname === `${BASE}/tickets/counts`)
      return Response.json({
        group: url.searchParams.get("group"),
        lanes: url.searchParams.getAll("value").map((value) => ({ value, stages: counts() })),
        ...echo,
      });
    if (url.pathname === `${BASE}/tickets/lanes`)
      return Response.json({
        group: url.searchParams.get("group"),
        lanes: [{ value: VIEWER }],
        has_more: false,
        next_cursor: null,
      });
    if (url.pathname === `${BASE}/tickets`)
      return Response.json({
        data: selected.filter((row) => row.stage_id === url.searchParams.get("stage_id")),
        next_cursor: null,
        ...echo,
        ...(url.searchParams.has("kind")
          ? { group: "kind", value: url.searchParams.get("kind") }
          : {}),
      });
    if (url.pathname === `${BASE}/read-state`)
      return page(
        selected
          .filter((row) => row.stage_id === url.searchParams.get("stage_id"))
          .map((row) => ({
            ticket_id: row.id,
            last_position: 1,
            seen_position: row.priority === 2 || seen.has(row.id) ? 1 : null,
            unread: row.priority !== 2 && !seen.has(row.id),
          })),
      );
    if (url.pathname === `${BASE}/tickets/search`)
      return page(
        selected.map((row) => ({ ...row, match: { field: "title", snippet: "", ranges: [] } })),
      );
    if (url.pathname === `${BASE}/tickets/owner-candidates`) return page([]);
    const ticket = rows.find((row) => url.pathname.startsWith(`${BASE}/tickets/${row.id}`));
    if (ticket) {
      if (url.pathname.endsWith("/seen")) {
        seen.add(ticket.id);
        return Response.json({ ticket_id: ticket.id, seen_position: 1 });
      }
      if (url.pathname.endsWith("/events"))
        return page([
          {
            id: "comment",
            position: 1,
            kind: "comment",
            user_id: VIEWER,
            session_id: null,
            payload: { text: "Priority update" },
            created_at: 1700000000,
          },
        ]);
      if (url.pathname.endsWith("/sign-offs"))
        return Response.json({ pending: [], approvals: [], stored_commits: [], last_position: 1 });
      if (url.pathname === `${BASE}/tickets/${ticket.id}`) return Response.json(ticket);
      if (
        ["/sessions", "/attachments", "/pull-requests"].some((path) => url.pathname.endsWith(path))
      )
        return page([]);
    }
    if (url.pathname === `${BASE}/identities`) return page([]);
    if (url.pathname === "/v1/me") return Response.json({ user_id: VIEWER });
    throw new Error(`Unexpected request ${url.pathname}${url.search}`);
  };
  return serveFactoryHttp((url) => reply(url, answer(url)));
}
function Location() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="location">{location.search}</output>
      <button type="button" onClick={() => navigate(-1)}>
        Back
      </button>
      <button type="button" onClick={() => navigate(1)}>
        Forward
      </button>
    </>
  );
}
function Board() {
  const [search, setSearch] = useState("");
  const location = useLocation();
  const navigate = useNavigate();
  const ticketId = new URLSearchParams(location.search).get("ticket");
  return (
    <>
      <input
        aria-label="Test search"
        value={search}
        onChange={(event) => setSearch(event.target.value)}
      />
      <FactoryTicketBoard
        projectId={PROJECT}
        projectName="Example"
        viewerId={VIEWER}
        stages={stages}
        kinds={[{ id: "bug", name: "Defect" }]}
        initialStageId="open"
        canEdit={false}
        groupings={["owner", "kind"]}
        groupingsReported
        actionFiltersSupported
        betaViews={null}
        viewNavigation={null}
        rulesOpen={false}
        rulesView={null}
        searchQuery={search}
        selectedTicketId={ticketId}
        scrollPaused={false}
      />
      {ticketId && (
        <FactoryTicketPanel
          projectId={PROJECT}
          ticketId={ticketId}
          stages={stages}
          canEdit={false}
          boardHref="/board"
          expanded={false}
          onExpandedChange={() => {}}
          onClose={() => navigate("/board")}
        />
      )}
    </>
  );
}
function mount(entry = "/board", entries = [entry]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <TooltipProvider>
          <MemoryRouter initialEntries={entries} initialIndex={entries.length - 1}>
            <Link to="/away">Leave</Link>
            <Link to="/board">Return</Link>
            <Location />
            <CardStatusProvider projectId={PROJECT} enabled={false} visible>
              <Routes>
                <Route path="/board" element={<Board />} />
                <Route path="/away" element={<p>Away</p>} />
              </Routes>
            </CardStatusProvider>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return { ...view, client };
}
async function openFilters() {
  fireEvent.keyDown(screen.getByRole("button", { name: /^Filter tickets/ }), { key: "ArrowDown" });
  await screen.findByRole("searchbox", { name: "Filter by" });
}
async function closeMenu() {
  fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
}
async function toggle(category: string, option: string) {
  await openFilters();
  fireEvent.click(screen.getByRole("menuitem", { name: new RegExp(`^${category}`) }));
  fireEvent.click(await screen.findByRole("menuitemcheckbox", { name: option }));
  await closeMenu();
}
async function expectStages(count: number) {
  for (const stage of stages) {
    // oxlint-disable-next-line no-await-in-loop
    const lane = within(await screen.findByRole("region", { name: stage.name }));
    // oxlint-disable-next-line no-await-in-loop
    await waitFor(() => {
      expect(lane.queryAllByTestId("factory-ticket-card")).toHaveLength(count);
      expect(
        within(lane.getByRole("heading")).getByText(String(count), { exact: true }),
      ).toBeVisible();
    });
  }
}
const params = () => new URLSearchParams(screen.getByTestId("location").textContent!);
beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => vi.unstubAllGlobals());

it("chooses multiple levels, persists reloads and keeps counts and unread markers on the same filter", async () => {
  const requests = serve();
  let view = mount();
  await expectStages(5);
  await toggle("Priority", "High");
  await expectStages(1);
  expect(
    screen
      .getAllByTestId("factory-card-comments")
      .every((node) => !node.hasAttribute("data-unread")),
  ).toBe(true);
  await toggle("Priority", "Urgent");
  await expectStages(2);
  expect(params().getAll("priority")).toEqual(["1", "2"]);
  expect(readSavedTicketFilters(STORAGE).priorities).toEqual([1, 2]);
  for (const stage of stages) {
    const lane = within(screen.getByRole("region", { name: stage.name }));
    expect(
      lane
        .getAllByTestId("factory-card-comments")
        .filter((node) => node.hasAttribute("data-unread")),
    ).toHaveLength(1);
  }
  const filtered = requests.filter((url) => url.searchParams.getAll("priority").length === 2);
  for (const suffix of ["/tickets", "/read-state", "/tickets/counts"])
    expect(filtered.some((url) => url.pathname.endsWith(suffix))).toBe(true);
  const reload = `/board?${params()}`;
  view.unmount();
  view.client.clear();
  view = mount(reload);
  await expectStages(2);
  await toggle("Ticket action", "Needs input");
  await expectStages(1);
  expect(params().getAll("priority")).toEqual(["1", "2"]);
  expect(params().get("needs")).toBe("input");
  await toggle("Ticket action", "Needs input");
  fireEvent.click(screen.getByRole("link", { name: "Leave" }));
  await screen.findByText("Away");
  fireEvent.click(screen.getByRole("link", { name: "Return" }));
  await expectStages(2);
  expect(params().getAll("priority")).toEqual(["1", "2"]);
  await openFilters();
  fireEvent.click(screen.getByRole("menuitem", { name: "Clear filters" }));
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  await expectStages(5);
  expect(params().has("priority")).toBe(false);
  expect(readSavedTicketFilters(STORAGE).priorities).toBeUndefined();
  view.client.clear();
});

it.each([
  { scenario: "without a refetch", delayed: false, needs: false },
  { scenario: "after an in-flight lane response arrives", delayed: true, needs: false },
  { scenario: "with Needs You without a refetch", delayed: false, needs: true },
  {
    scenario: "with Needs You after an in-flight lane response arrives",
    delayed: true,
    needs: true,
  },
])("clears a priority-filtered ticket's dot $scenario", async ({ delayed, needs }) => {
  let releaseLane!: () => void;
  const laneHeld = new Promise<void>((resolve) => {
    releaseLane = resolve;
  });
  let laneStarted!: () => void;
  const lanePending = new Promise<void>((resolve) => {
    laneStarted = resolve;
  });
  let releaseSeen!: () => void;
  const seenHeld = new Promise<void>((resolve) => {
    releaseSeen = resolve;
  });
  let holdLane = false;
  serve(undefined, async (url, response) => {
    if (url.pathname.endsWith("/seen")) await seenHeld;
    if (
      holdLane &&
      url.pathname === `${BASE}/tickets` &&
      url.searchParams.get("stage_id") === "open"
    ) {
      holdLane = false;
      laneStarted();
      await laneHeld;
    }
    return response;
  });
  const view = mount(`/board?${needs ? "needs=you&" : ""}priority=1`);
  await expectStages(1);
  const lane = within(screen.getByRole("region", { name: "Open" }));
  const marker = () => lane.getByTestId("factory-card-comments");
  expect(marker()).toHaveAttribute("data-unread");
  // Hold any refresh so the cached marker must clear from the acknowledgement itself.
  holdLane = true;
  let refresh: Promise<void> | undefined;
  if (delayed) {
    refresh = view.client.invalidateQueries({
      predicate: (query) => query.queryKey.includes("lane"),
    });
    await lanePending;
  }
  fireEvent.click(lane.getByRole("link", { name: /Open work 1/ }));
  await screen.findByText("Priority update");
  await act(async () => releaseSeen());
  if (delayed) {
    await act(async () => {
      releaseLane();
      await refresh;
    });
  }
  await waitFor(() => expect(marker()).not.toHaveAttribute("data-unread"));
  view.unmount();
  view.client.clear();
});

it("restores URL choices through Back and Forward without overwriting the remembered selection", async () => {
  serve();
  localStorage.setItem(STORAGE, JSON.stringify({ owners: [], priorities: [4] }));
  const view = mount("/board?priority=1", ["/board?priority=0", "/board?priority=1"]);
  await expectStages(1);
  expect(screen.getByText("Open work 1")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Back" }));
  await screen.findByText("Open work 0");
  expect(params().getAll("priority")).toEqual(["0"]);
  fireEvent.click(screen.getByRole("button", { name: "Forward" }));
  await screen.findByText("Open work 1");
  expect(readSavedTicketFilters(STORAGE).priorities).toEqual([4]);
  view.client.clear();
});

it("sets Priority aside during search, disables it with a reason, and restores it when search clears", async () => {
  const requests = serve();
  const view = mount("/board?priority=1&priority=2");
  await expectStages(2);
  const before = requests.length;
  fireEvent.change(screen.getByRole("textbox", { name: "Test search" }), {
    target: { value: "work" },
  });
  await waitFor(() =>
    expect(requests.slice(before).some((url) => url.pathname.endsWith("/search"))).toBe(true),
  );
  expect(requests.slice(before).every((url) => !url.searchParams.has("priority"))).toBe(true);
  await openFilters();
  expect(
    screen.getByRole("menuitem", { name: /Clear the search to filter by priority/ }),
  ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  expect(params().getAll("priority")).toEqual(["1", "2"]);
  fireEvent.change(screen.getByRole("textbox", { name: "Test search" }), { target: { value: "" } });
  await expectStages(2);
  view.client.clear();
});

it.each([
  ["/board?owner=viewer%40example.com", "Clear the Owner filter to filter by priority."],
  ["/board?kind=bug", "Clear the Kind filter to filter by priority."],
])("explains why Priority is unavailable for %s", async (entry, reason) => {
  serve();
  const view = mount(entry);
  await screen.findByText("Open work 0");
  await openFilters();
  expect(screen.getByRole("menuitem", { name: new RegExp(reason) })).toHaveAttribute(
    "aria-disabled",
    "true",
  );
  await closeMenu();
  view.client.clear();
});

it.each(["Owner", "Kind"])("disables Priority while Group by %s is active", async (group) => {
  serve();
  const view = mount();
  await expectStages(5);
  fireEvent.keyDown(screen.getByRole("button", { name: /^Group/ }), { key: "ArrowDown" });
  await userEvent
    .setup()
    .click(await screen.findByRole("menuitemradio", { name: new RegExp(`^${group}$`) }));
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  await openFilters();
  expect(
    screen.getByRole("menuitem", { name: /Clear Group by to filter by priority/ }),
  ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  view.client.clear();
});

it("explains all three reverse restrictions and clears Priority to enable them", async () => {
  serve();
  const view = mount("/board?priority=0");
  await expectStages(1);
  await openFilters();
  for (const name of ["owner", "kind"])
    expect(
      screen.getByRole("menuitem", {
        name: new RegExp(`Clear the Priority filter to filter by ${name}`),
      }),
    ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  fireEvent.keyDown(screen.getByRole("button", { name: /^Group/ }), { key: "ArrowDown" });
  for (const name of ["Owner", "Kind"])
    expect(
      screen.getByRole("menuitemradio", {
        name: new RegExp(`^${name}Clear the Priority filter to group tickets`),
      }),
    ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  await toggle("Priority", "No priority");
  await expectStages(5);
  expect(params().has("priority")).toBe(false);
  expect(readSavedTicketFilters(STORAGE).priorities).toBeUndefined();
  await openFilters();
  expect(screen.getByRole("menuitem", { name: /^Owner/ })).not.toHaveAttribute(
    "aria-disabled",
    "true",
  );
  await closeMenu();
  view.client.clear();
});

it.each(["/tickets", "/tickets/counts", "/read-state"])(
  "refuses an older server missing the priority echo from %s",
  async (endpoint) => {
    serve(endpoint);
    const view = mount("/board?priority=2");
    await screen.findAllByText("This server can't filter tickets by Priority.");
    if (endpoint !== "/tickets/counts")
      expect(screen.queryAllByTestId("factory-ticket-card")).toHaveLength(0);
    view.client.clear();
  },
);

it("offers all five Priority choices inline at phone width", async () => {
  vi.stubGlobal("matchMedia", (query: string) => ({
    matches: query.includes("max-width"),
    media: query,
    addEventListener() {},
    removeEventListener() {},
    addListener() {},
    removeListener() {},
    dispatchEvent: () => true,
  }));
  serve();
  const view = mount();
  await screen.findByText("Open work 0");
  await openFilters();
  for (const name of ["Urgent", "High", "Medium", "Low", "No priority"])
    expect(screen.getByRole("menuitemcheckbox", { name })).toBeVisible();
  fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "No priority" }));
  await closeMenu();
  await screen.findByText("Open work 0");
  expect(params().getAll("priority")).toEqual(["0"]);
  view.client.clear();
});
