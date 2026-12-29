// Kind journeys guard counts, markers, saved choices and exclusions from priority sorting.
import { useState } from "react";
import userEvent from "@testing-library/user-event";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { focusManager, QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  factoryKeys,
  getFactorySettings,
  ticketGroupings,
  type TicketGroup,
} from "@/lib/factoryApi";
import { serveFactoryHttp } from "@/test/factoryHttp";
import { FactoryTicketBoard } from "./FactoryTicketBoard";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import { readSavedTicketFilters, ticketFilterStorageKey } from "./factoryTicketFilters";

const PROJECT = "0123456789abcdef0123456789abcdef";
const VIEWER = "viewer@example.com";
const BASE = `/v1/projects/${PROJECT}`;
const STORAGE = ticketFilterStorageKey(PROJECT, VIEWER);
const kinds = [
  { id: "bug", name: "Defect" },
  { id: "feature", name: "Feature" },
];
const stages = [
  { id: "open", name: "Open" },
  { id: "done", name: "Done", is_complete: true },
];
const tickets = stages.flatMap((stage, stageIndex) =>
  ["bug", "bug", ""].map((kind, index) => ({
    id: (stageIndex * 3 + index + 1).toString(16).padStart(32, "0"),
    project_id: PROJECT,
    title: `${stage.name} work ${index + 1}`,
    description: "",
    stage_id: stage.id,
    labels: [],
    related_ids: [],
    requested_by: VIEWER,
    owner_id: index === 1 ? "other@example.com" : VIEWER,
    comment_count: 1,
    last_position: 1,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_000,
    ask: null,
    kind,
    needsInput: index !== 1,
  })),
);

function serve(rows = () => tickets, override?: (url: URL) => Response | undefined) {
  const selected = (url: URL, kind = url.searchParams.get("kind")) =>
    rows().filter(
      (ticket) =>
        (kind === null || ticket.kind === kind) &&
        (!url.searchParams.has("owner") ||
          url.searchParams.getAll("owner").includes(ticket.owner_id)) &&
        (!url.searchParams.has("needs") || ticket.needsInput),
    );
  const counts = (matching: typeof tickets) =>
    stages.map((stage) => ({
      id: stage.id,
      count: matching.filter((ticket) => ticket.stage_id === stage.id).length,
      more: false,
    }));
  return serveFactoryHttp((url) => {
    const reply = override?.(url);
    if (reply) return reply;
    const page = (data: unknown) => Response.json({ data, next_cursor: null });
    if (url.pathname === `${BASE}/tickets/lanes`) {
      const lanes =
        url.searchParams.get("group") === "owner"
          ? [{ value: VIEWER }]
          : [
              ...(rows().some((ticket) => ticket.kind === "bug")
                ? [{ value: "bug", label: "Defect" }]
                : []),
              ...(rows().some((ticket) => ticket.kind === "")
                ? [{ value: "", no_value: true }]
                : []),
            ];
      const offset = url.searchParams.has("after") ? 1 : 0;
      return Response.json({
        group: url.searchParams.get("group"),
        lanes: lanes.slice(offset, offset + 1),
        next_cursor: offset + 1 < lanes.length ? "kind/page#2" : null,
        has_more: offset + 1 < lanes.length,
      });
    }
    if (url.pathname === `${BASE}/tickets/counts`)
      return Response.json({
        group: url.searchParams.get("group"),
        lanes: url.searchParams.getAll("value").map((value) => ({
          value,
          stages: counts(selected(url, url.searchParams.get("group") === "kind" ? value : null)),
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
        ...(url.searchParams.has("kind")
          ? { group: "kind", value: url.searchParams.get("kind") }
          : {}),
      });
    if (url.pathname === `${BASE}/read-state`)
      return page(
        tickets
          .filter((ticket) => ticket.stage_id === url.searchParams.get("stage_id"))
          .map((ticket) => ({
            ticket_id: ticket.id,
            last_position: 1,
            seen_position: null,
            unread: true,
          })),
      );
    if (url.pathname === `${BASE}/tickets/search`)
      return page(
        selected(url, null).map((ticket) => ({
          ...ticket,
          match: { field: "title", snippet: ticket.title, ranges: [] },
        })),
      );
    if (url.pathname === "/v1/me") return Response.json({ user_id: VIEWER });
    if (url.pathname === `${BASE}/tickets/owner-candidates`) return page([]);
    throw new Error(`Unexpected request: ${url.pathname}${url.search}`);
  });
}

function Location() {
  const location = useLocation();
  return <output data-testid="location">{location.search}</output>;
}

function Board({
  groups,
  registry,
}: {
  groups: TicketGroup[];
  registry: typeof kinds | undefined;
}) {
  const [search, setSearch] = useState("");
  return (
    <>
      <label>
        Test search
        <input
          aria-label="Test search"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
        />
      </label>
      <FactoryTicketBoard
        projectId={PROJECT}
        projectName="Synthetic"
        viewerId={VIEWER}
        stages={stages}
        kinds={registry}
        initialStageId="open"
        canEdit={false}
        groupings={groups}
        groupingsReported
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

function SettingsBoard() {
  const settings = useQuery({
    queryKey: factoryKeys.settings(PROJECT),
    queryFn: () => getFactorySettings(PROJECT),
    staleTime: Infinity,
  });
  return settings.data ? (
    <Board groups={ticketGroupings(settings.data)} registry={settings.data.work_rules?.kinds} />
  ) : null;
}

function settingsReply(registry: typeof kinds | undefined, groups = ["owner", "kind"]) {
  return Response.json({
    enabled: true,
    mandate: "",
    stages: { stages },
    permission_level: 3,
    ticket_filters: true,
    ticket_filter_groups: groups,
    work_rules: {
      format: 3,
      approvals: [],
      ...(registry === undefined ? {} : { kinds: registry }),
    },
  });
}

function mount(
  entry = "/board",
  groups: TicketGroup[] = ["owner", "kind"],
  options: { refresh?: boolean; appDefaults?: boolean; settings?: boolean } = {},
) {
  const client = new QueryClient({
    defaultOptions: {
      queries: options.appDefaults ? { ...APP_QUERY_DEFAULTS, retryDelay: 1 } : { retry: false },
    },
  });
  const view = (currentGroups: TicketGroup[]) => (
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <MemoryRouter initialEntries={[entry]}>
          <Link to="/away">Leave</Link>
          <Link to="/board">Return</Link>
          <CardStatusProvider projectId={PROJECT} enabled={options.refresh === true} visible>
            <Routes>
              <Route
                path="/board"
                element={
                  options.settings ? (
                    <SettingsBoard />
                  ) : (
                    <Board groups={currentGroups} registry={kinds} />
                  )
                }
              />
              <Route path="/away" element={<p>Away</p>} />
            </Routes>
          </CardStatusProvider>
          <Location />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>
  );
  const result = render(view(groups));
  return { ...result, client, groups: (next: TicketGroup[]) => result.rerender(view(next)) };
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
async function chooseGroup(name: string) {
  fireEvent.keyDown(screen.getByRole("button", { name: /^Group/ }), { key: "ArrowDown" });
  await userEvent.setup().click(await screen.findByRole("menuitemradio", { name }));
  await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
}
async function expectStages(expected: number) {
  await Promise.all(
    stages.map(async (stage) => {
      const lane = within(await screen.findByRole("region", { name: stage.name }));
      await waitFor(() => {
        expect(lane.queryAllByTestId("factory-ticket-card")).toHaveLength(expected);
        if (expected === 0) {
          expect(
            lane.getByText(
              stage.id === "open" ? "Nothing new right now." : "Nothing in Done right now.",
            ),
          ).toBeVisible();
        }
        expect(
          within(lane.getByRole("heading")).getByText(String(expected), { exact: true }),
        ).toBeVisible();
      });
    }),
  );
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => {
  vi.unstubAllGlobals();
  focusManager.setFocused(undefined);
});

it.each([
  { label: "unfiltered", params: "", kind: undefined, needs: undefined, count: 3 },
  {
    label: "Owner",
    params: "?owner=viewer%40example.com",
    kind: undefined,
    needs: undefined,
    count: 2,
  },
  { label: "Needs", params: "?needs=input", kind: undefined, needs: "input", count: 2 },
  {
    label: "Owner+Needs",
    params: "?needs=input&owner=viewer%40example.com",
    kind: undefined,
    needs: "input",
    count: 2,
  },
  { label: "named kind", params: "?kind=bug", kind: "bug", needs: undefined, count: 2 },
  { label: "No kind", params: "?kind=", kind: "", needs: undefined, count: 1 },
  {
    label: "kind and Needs",
    params: "?kind=bug&needs=input",
    kind: "bug",
    needs: "input",
    count: 1,
  },
])(
  "keeps first-load lists, counts and unread state consistent for $label",
  async ({ params, kind, needs, count }) => {
    const requests = serve();
    const owner = new URLSearchParams(params).get("owner") ?? undefined;
    const filtered = kind !== undefined || needs !== undefined || owner !== undefined;
    const { client } = mount(`/board${params}`);
    await expectStages(count);
    const expected = stages.flatMap((stage) => [
      `${BASE}/tickets?${new URLSearchParams({ stage_id: stage.id, limit: "50", ...(needs ? { needs } : {}), ...(owner ? { owner } : {}), ...(kind === undefined ? {} : { kind }) })}`,
      ...(!filtered ? [`${BASE}/read-state?stage_id=${stage.id}&limit=50`] : []),
    ]);
    if (kind === undefined) {
      const summary = new URLSearchParams({
        ...(needs ? { needs } : {}),
        ...(owner ? { owner } : {}),
      });
      expected.push(`${BASE}/tickets/summary${summary.size ? `?${summary}` : ""}`);
    } else
      expected.push(
        `${BASE}/tickets/counts?${new URLSearchParams({ group: "kind", value: kind, ...(needs ? { needs } : {}) })}`,
      );
    expect(requests.map((url) => `${url.pathname}${url.search}`).sort()).toEqual(expected.sort());
    expect(
      screen
        .getAllByTestId("factory-card-comments")
        .every((comments) => comments.hasAttribute("data-unread")),
    ).toBe(!filtered);
    expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe(
      kind ?? null,
    );
    client.clear();
  },
);

it("offers configured kinds without reading lanes and combines Kind with Needs", async () => {
  const requests = serve();
  const { client, groups } = mount();
  await expectStages(3);
  await openFilters();
  fireEvent.click(screen.getByRole("menuitem", { name: /^Kind/ }));
  for (const name of ["Defect", "Feature", "No kind"])
    expect(screen.getByRole("menuitemcheckbox", { name })).toBeVisible();
  fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Defect" }));
  await closeMenu();
  await expectStages(2);
  expect(
    screen
      .getAllByTestId("factory-card-comments")
      .every((comments) => !comments.hasAttribute("data-unread")),
  ).toBe(true);
  expect(readSavedTicketFilters(STORAGE).kind).toBe("bug");
  await openFilters();
  expect(
    screen.getByRole("menuitem", { name: /Clear the Kind filter to filter by owner/ }),
  ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  await toggle("Ticket action", "Needs input");
  await expectStages(1);
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("needs")).toBe(
    "input",
  );
  await toggle("Ticket action", "Needs input");
  await expectStages(2);
  expect(requests.filter((url) => url.pathname.endsWith("/lanes"))).toEqual([]);
  groups(["owner"]);
  await waitFor(() => expect(readSavedTicketFilters(STORAGE).kind).toBeUndefined());
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).has("kind")).toBe(false);
  await openFilters();
  expect(screen.queryByRole("menuitem", { name: /^Kind/ })).toBeNull();
  await closeMenu();
  client.clear();
});

it("groups by Kind and switches the selected lane to No kind", async () => {
  const requests = serve();
  const { client } = mount("/board?kind=bug");
  await expectStages(2);
  const beforeGrouping = requests.length;
  fireEvent.keyDown(screen.getByRole("button", { name: /^Group/ }), { key: "ArrowDown" });
  expect(
    await screen.findByRole("menuitemradio", { name: /Clear the Kind filter to group by owner/ }),
  ).toHaveAttribute("aria-disabled", "true");
  fireEvent.click(screen.getByRole("menuitemradio", { name: "Kind" }));
  const defect = await screen.findByRole("region", { name: "Defect lane" });
  await within(defect).findByText("Open work 1");
  await within(defect).findByText("Done work 1");
  expect(
    requests
      .slice(beforeGrouping)
      .map((url) => `${url.pathname}${url.search}`)
      .sort(),
  ).toEqual(
    [
      `${BASE}/tickets/counts?group=kind&value=bug`,
      `${BASE}/tickets?stage_id=done&kind=bug&limit=10`,
      `${BASE}/tickets?stage_id=open&kind=bug&limit=10`,
    ].sort(),
  );
  expect(screen.queryByRole("region", { name: "No kind lane" })).toBeNull();
  for (const stage of stages)
    expect(
      within(screen.getByRole("heading", { name: new RegExp(`^${stage.name}`) })).getByText("2", {
        exact: true,
      }),
    ).toBeVisible();
  await toggle("Kind", "No kind");
  await screen.findByRole("region", { name: "No kind lane" });
  await waitFor(() => {
    for (const stage of stages)
      expect(
        within(screen.getByRole("heading", { name: new RegExp(`^${stage.name}`) })).getByText("1", {
          exact: true,
        }),
      ).toBeVisible();
  });
  expect(screen.queryByRole("region", { name: "Defect lane" })).toBeNull();
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe("");
  expect(readSavedTicketFilters(STORAGE).kind).toBe("");
  expect(requests.filter((url) => url.pathname.endsWith("/lanes"))).toEqual([]);
  client.clear();
});

it("restores No kind on return by link and clears it when unchecked", async () => {
  serve();
  const { client } = mount();
  await expectStages(3);
  await toggle("Kind", "No kind");
  await expectStages(1);
  fireEvent.click(screen.getByRole("link", { name: "Leave" }));
  await screen.findByText("Away");
  fireEvent.click(screen.getByRole("link", { name: "Return" }));
  await expectStages(1);
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe("");
  expect(readSavedTicketFilters(STORAGE).kind).toBe("");
  await toggle("Kind", "No kind");
  await expectStages(3);
  client.clear();
});

it("sets Kind and grouping aside during search and restores them afterwards", async () => {
  const requests = serve();
  localStorage.setItem(STORAGE, JSON.stringify({ owners: [], kind: "" }));
  const { client } = mount("/board?kind=");
  await expectStages(1);
  await chooseGroup("Kind");
  await screen.findByRole("region", { name: "No kind lane" });
  const startSearch = requests.length;
  fireEvent.change(screen.getByRole("textbox", { name: "Test search" }), {
    target: { value: "work" },
  });
  await screen.findAllByTestId("factory-ticket-search-result");
  expect(screen.queryByRole("button", { name: /^Group/ })).toBeNull();
  expect(screen.queryByRole("region", { name: "No kind lane" })).toBeNull();
  await openFilters();
  expect(
    screen.getByRole("menuitem", { name: /Clear the search to filter by kind/ }),
  ).toHaveAttribute("aria-disabled", "true");
  expect(screen.getByRole("menuitem", { name: "Clear filters" })).toBeVisible();
  await closeMenu();
  expect(
    requests
      .slice(startSearch)
      .map((url) => `${url.pathname}${url.search}`)
      .sort(),
  ).toEqual([`${BASE}/tickets/search?q=work`, `${BASE}/tickets/summary?q=work`].sort());
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe("");
  expect(readSavedTicketFilters(STORAGE).kind).toBe("");
  fireEvent.change(screen.getByRole("textbox", { name: "Test search" }), { target: { value: "" } });
  await screen.findByRole("region", { name: "No kind lane" });
  expect(screen.getByRole("button", { name: "Group: Kind" })).toBeVisible();
  await chooseGroup("None");
  await expectStages(1);
  client.clear();
});

it("excludes the Kind filter only from Owner filters and Owner grouping", async () => {
  serve();
  const { client } = mount();
  await expectStages(3);
  await chooseGroup("Kind");
  await openFilters();
  expect(screen.getByRole("menuitem", { name: /^Owner/ })).not.toHaveAttribute(
    "aria-disabled",
    "true",
  );
  await closeMenu();
  await chooseGroup("Owner");
  await openFilters();
  expect(
    screen.getByRole("menuitem", { name: /Clear Group by Owner to filter by kind/ }),
  ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  await chooseGroup("None");
  await toggle("Owner", "Yours");
  await chooseGroup("Kind");
  await openFilters();
  expect(
    screen.getByRole("menuitem", { name: /Clear the Owner filter to filter by kind/ }),
  ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  client.clear();
});

it.each(["Owner first", "Kind grouping first"])(
  "preserves Owner filtering with Group by Kind and main's requests: %s",
  async (order) => {
    const requests = serve();
    const { client } = mount();
    await expectStages(3);
    if (order === "Owner first") {
      await toggle("Owner", "Yours");
      await expectStages(2);
    } else {
      await chooseGroup("Kind");
      const lane = await screen.findByRole("region", { name: "Defect lane" });
      await within(lane).findByText("Open work 2");
      await within(lane).findByText("Done work 2");
    }
    const beforeCombination = requests.length;
    if (order === "Owner first") await chooseGroup("Kind");
    else await toggle("Owner", "Yours");
    await screen.findByRole("button", { name: "Group: Kind" });
    const lane = await screen.findByRole("region", { name: "Defect lane" });
    await within(lane).findByText("Open work 1");
    await within(lane).findByText("Done work 1");
    await waitFor(() => expect(client.isFetching()).toBe(0));
    const groupRequests = [
      `${BASE}/tickets/lanes?group=kind`,
      `${BASE}/tickets/counts?group=kind&value=bug&owner=viewer%40example.com`,
      ...stages.map(
        (stage) =>
          `${BASE}/tickets?owner=viewer%40example.com&stage_id=${stage.id}&kind=bug&limit=10`,
      ),
    ];
    const since = (index: number) =>
      requests
        .slice(index)
        .map((url) => `${url.pathname}${url.search}`)
        .sort();
    expect(since(beforeCombination)).toEqual(
      [
        ...groupRequests,
        ...(order === "Kind grouping first"
          ? [`${BASE}/tickets/summary?owner=viewer%40example.com`]
          : []),
      ].sort(),
    );
    expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("owner")).toBe(
      VIEWER,
    );
    for (const stage of stages) {
      const cell = within(lane).getByRole("group", { name: stage.name });
      expect(within(cell).getAllByTestId("factory-ticket-card")).toHaveLength(1);
      expect(cell.firstElementChild).toHaveTextContent(/^1$/);
    }
    expect(within(lane).queryByText("Open work 2")).toBeNull();
    const beforeFocus = requests.length;
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await waitFor(() =>
      expect(since(beforeFocus)).toEqual(
        [...groupRequests, `${BASE}/tickets/summary?owner=viewer%40example.com`].sort(),
      ),
    );
    await waitFor(() => expect(client.isFetching()).toBe(0));
    const laneKey = [...factoryKeys.boardView(PROJECT, VIEWER, {}), "group", "kind", "lanes"];
    expect(client.getQueryData(laneKey)).toBeDefined();
    await chooseGroup("None");
    await expectStages(2);
    await waitFor(() => expect(client.getQueryState(laneKey)).toBeUndefined());
    const beforeReopen = requests.length;
    await chooseGroup("Kind");
    await screen.findByRole("region", { name: "Defect lane" });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(since(beforeReopen)).toEqual(groupRequests.sort());
    client.clear();
  },
);

it.each([
  { label: "saved on a bare URL", entry: "/board", kind: undefined, count: 3 },
  { label: "saved with No owner", entry: "/board?owner=", kind: undefined, count: 0 },
  { label: "applied named kind", entry: "/board?kind=bug", kind: "bug", count: 2 },
  { label: "applied No kind", entry: "/board?kind=", kind: "", count: 1 },
])("keeps validation off every 30-second refresh: $label", async ({ entry, kind, count }) => {
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
  const requests = serve();
  localStorage.setItem(STORAGE, JSON.stringify({ owners: [], kind: kind ?? "bug" }));
  const view = mount(entry, ["owner", "kind"], { refresh: true });
  try {
    await expectStages(count);
    const owner = new URLSearchParams(entry.split("?")[1]).get("owner");
    const expected = [
      ...(kind === undefined
        ? [`${BASE}/tickets/summary${owner === null ? "" : "?owner="}`]
        : [`${BASE}/tickets/counts?group=kind&value=${kind}`]),
      ...stages.flatMap((stage) => [
        `${BASE}/tickets?${new URLSearchParams({ stage_id: stage.id, limit: "50", ...(owner === null ? {} : { owner }), ...(kind === undefined ? {} : { kind }) })}`,
        ...(owner === null && kind === undefined
          ? [`${BASE}/read-state?stage_id=${stage.id}&limit=50`]
          : []),
      ]),
    ].sort();
    const tick = async () => {
      const start = requests.length;
      await act(() => vi.advanceTimersByTimeAsync(30_000));
      expect(
        requests
          .slice(start)
          .map((url) => `${url.pathname}${url.search}`)
          .sort(),
      ).toEqual(expected);
      expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe(
        kind ?? null,
      );
      expect(readSavedTicketFilters(STORAGE).kind).toBe(kind ?? "bug");
    };
    await tick();
    await tick();
    const startInvalidation = requests.length;
    await act(() => view.client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT) }));
    expect(
      requests
        .slice(startInvalidation)
        .map((url) => `${url.pathname}${url.search}`)
        .sort(),
    ).toEqual(expected);
    expect(requests.filter((url) => url.pathname.endsWith("/lanes"))).toEqual([]);
  } finally {
    view.unmount();
    view.client.clear();
    vi.useRealTimers();
  }
});

it.each([
  { kind: "bug", label: "Defect", count: 2 },
  { kind: "", label: "No kind", count: 1 },
  { kind: "feature", label: "Feature", count: 0 },
])("refreshes a single $label lane without discovering lanes", async ({ kind, label, count }) => {
  vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval"] });
  let rows = tickets;
  const requests = serve(() => rows);
  const view = mount(`/board?${new URLSearchParams({ kind })}`, ["owner", "kind"], {
    refresh: true,
  });
  try {
    await expectStages(count);
    if (kind === "feature") {
      localStorage.setItem(STORAGE, JSON.stringify({ owners: [], kind }));
      expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe(
        kind,
      );
      await openFilters();
      fireEvent.click(screen.getByRole("menuitem", { name: /^Kind/ }));
      expect(screen.getByRole("menuitemcheckbox", { name: "Feature" })).toHaveAttribute(
        "aria-checked",
        "true",
      );
      await closeMenu();
    }
    const firstGroupedRequest = requests.length;
    await chooseGroup("Kind");
    const lane = await screen.findByRole("region", { name: `${label} lane` });
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    expect(within(lane).queryAllByTestId("factory-ticket-card")).toHaveLength(
      count * stages.length,
    );
    expect(screen.queryByLabelText("Loading lanes")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    for (const stage of stages) {
      expect(within(lane).getByRole("group", { name: stage.name })).toBeVisible();
      expect(
        within(screen.getByRole("heading", { name: new RegExp(`^${stage.name}`) })).getByText(
          String(count),
          { exact: true },
        ),
      ).toBeVisible();
    }
    const expected = [
      `${BASE}/tickets/counts?${new URLSearchParams({ group: "kind", value: kind })}`,
      ...(count === 0
        ? []
        : stages.map(
            (stage) =>
              `${BASE}/tickets?${new URLSearchParams({ stage_id: stage.id, kind, limit: "10" })}`,
          )),
    ].sort();
    const since = (start: number) =>
      requests
        .slice(start)
        .map((url) => `${url.pathname}${url.search}`)
        .sort();
    expect(since(firstGroupedRequest)).toEqual(expected);
    const tick = async () => {
      const start = requests.length;
      await act(() => vi.advanceTimersByTimeAsync(30_000));
      expect(since(start)).toEqual(expected);
      expect(screen.queryByLabelText("Loading lanes")).toBeNull();
    };
    await tick();
    await tick();
    const startInvalidation = requests.length;
    await act(() => view.client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT) }));
    expect(since(startInvalidation)).toEqual(expected);
    expect(requests.filter((url) => url.pathname.endsWith("/lanes"))).toEqual([]);
    expect(within(lane).queryAllByTestId("factory-ticket-card")).toHaveLength(
      count * stages.length,
    );
    fireEvent.click(within(lane).getByRole("button", { name: new RegExp(`^${label}`) }));
    expect(within(lane).queryByRole("group")).toBeNull();
    rows = stages.flatMap((stage, index) =>
      Array.from({ length: count + 1 }, (_, offset) => ({
        ...tickets[index * 3],
        id: `${stage.id}-${offset}`,
        kind,
      })),
    );
    await waitFor(() => expect(view.client.isFetching()).toBe(0));
    const beforeCollapsedTick = requests.length;
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(since(beforeCollapsedTick)).toEqual([
      `${BASE}/tickets/counts?${new URLSearchParams({ group: "kind", value: kind })}`,
    ]);
    await Promise.all(
      stages.map((stage) =>
        waitFor(() =>
          expect(
            within(screen.getByRole("heading", { name: new RegExp(`^${stage.name}`) })).getByText(
              String(count + 1),
              { exact: true },
            ),
          ).toBeVisible(),
        ),
      ),
    );
    expect(within(lane).queryByRole("group")).toBeNull();
    expect(requests.filter((url) => url.pathname.endsWith("/lanes"))).toEqual([]);
    if (kind === "feature") {
      rows = tickets;
      await act(() => view.client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT) }));
      expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe(
        kind,
      );
      view.unmount();
      view.client.clear();
      const remount = mount("/board?kind=feature");
      await expectStages(0);
      expect(readSavedTicketFilters(STORAGE).kind).toBe("feature");
      remount.unmount();
      remount.client.clear();
    }
  } finally {
    view.unmount();
    view.client.clear();
    vi.useRealTimers();
  }
});

it.each([
  { kind: "bug", label: "Defect", initial: 2 },
  { kind: "", label: "No kind", initial: 1 },
])("keeps an empty $label choice through refetch and remount", async ({ kind, label, initial }) => {
  let empty = false;
  const requests = serve(() =>
    empty ? tickets.filter((ticket) => ticket.kind !== kind) : tickets,
  );
  const entry = `/board?${new URLSearchParams({ kind })}`;
  localStorage.setItem(STORAGE, JSON.stringify({ owners: [], kind }));
  const first = mount(entry);
  await expectStages(initial);
  empty = true;
  await act(() => first.client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT) }));
  await expectStages(0);
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe(kind);
  expect(readSavedTicketFilters(STORAGE).kind).toBe(kind);
  first.unmount();
  first.client.clear();
  const second = mount(entry);
  await expectStages(0);
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe(kind);
  expect(readSavedTicketFilters(STORAGE).kind).toBe(kind);
  await openFilters();
  fireEvent.click(screen.getByRole("menuitem", { name: /^Kind/ }));
  expect(await screen.findByRole("menuitemcheckbox", { name: label })).toHaveAttribute(
    "aria-checked",
    "true",
  );
  expect(screen.getByRole("menuitemcheckbox", { name: "Feature" })).toBeVisible();
  await closeMenu();
  expect(requests.filter((url) => url.pathname.endsWith("/lanes"))).toEqual([]);
  await chooseGroup("Kind");
  const lane = await screen.findByRole("region", { name: `${label} lane` });
  await waitFor(() => expect(second.client.isFetching()).toBe(0));
  expect(within(lane).queryAllByTestId("factory-ticket-card")).toHaveLength(0);
  for (const stage of stages) {
    expect(
      within(screen.getByRole("heading", { name: new RegExp(`^${stage.name}`) })).getByText("0", {
        exact: true,
      }),
    ).toBeVisible();
  }
  second.client.clear();
});

it("reuses unfiltered lane pages when Needs changes", async () => {
  const requests = serve();
  const { client } = mount("/board", ["owner", "kind"], { appDefaults: true });
  await expectStages(3);
  await chooseGroup("Kind");
  const lane = await screen.findByRole("region", { name: "Defect lane" });
  await within(lane).findByText("Open work 2");
  const start = requests.length;
  await toggle("Ticket action", "Needs input");
  const shown = await screen.findByRole("region", { name: "Defect lane" });
  await within(shown).findByText("Open work 1");
  await within(shown).findByText("Done work 1");
  expect(within(shown).getAllByTestId("factory-ticket-card")).toHaveLength(2);
  expect(within(shown).queryByText("Open work 2")).toBeNull();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(
    requests
      .slice(start)
      .map((url) => `${url.pathname}${url.search}`)
      .sort(),
  ).toEqual(
    [
      `${BASE}/tickets/summary?needs=input`,
      `${BASE}/tickets/counts?group=kind&value=bug&needs=input`,
      ...stages.map(
        (stage) => `${BASE}/tickets?needs=input&stage_id=${stage.id}&kind=bug&limit=10`,
      ),
    ].sort(),
  );
  expect(requests.slice(start).filter((url) => url.pathname.endsWith("/lanes"))).toEqual([]);
  client.clear();
});

it("keeps Kind without a registry, then drops a removed kind while preserving Needs", async () => {
  let registry: typeof kinds | undefined = kinds;
  serve(
    () => tickets,
    (url) => (url.pathname === `${BASE}/factory` ? settingsReply(registry) : undefined),
  );
  localStorage.setItem(STORAGE, JSON.stringify({ owners: [], kind: "bug", needs: "input" }));
  const view = mount("/board?kind=bug&needs=input", undefined, { settings: true });
  await expectStages(1);
  registry = undefined;
  await act(() => view.client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT) }));
  await expectStages(1);
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe("bug");
  expect(readSavedTicketFilters(STORAGE)).toEqual({ owners: [], kind: "bug", needs: "input" });
  await openFilters();
  fireEvent.click(screen.getByRole("menuitem", { name: /^Kind/ }));
  expect(screen.getByRole("menuitemcheckbox", { name: "bug" })).toHaveAttribute(
    "aria-checked",
    "true",
  );
  expect(screen.getByRole("menuitemcheckbox", { name: "bug" })).not.toHaveAttribute(
    "aria-disabled",
    "true",
  );
  expect(screen.getByRole("menuitemcheckbox", { name: "No kind" })).not.toHaveAttribute(
    "aria-disabled",
    "true",
  );
  fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "bug" }));
  await closeMenu();
  await expectStages(2);
  await toggle("Kind", "No kind");
  await expectStages(1);
  expect(screen.getByText("Open work 3")).toBeVisible();
  expect(screen.queryByText("Open work 1")).toBeNull();
  expect(readSavedTicketFilters(STORAGE)).toEqual({ owners: [], kind: "", needs: "input" });
  registry = kinds;
  await act(() => view.client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT) }));
  await toggle("Kind", "Defect");
  await expectStages(1);
  registry = kinds.filter((kind) => kind.id !== "bug");
  await act(() => view.client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT) }));
  await waitFor(() =>
    expect(new URLSearchParams(screen.getByTestId("location").textContent!).has("kind")).toBe(
      false,
    ),
  );
  await expectStages(2);
  const expectNeedsOnly = () => {
    const search = new URLSearchParams(screen.getByTestId("location").textContent!);
    expect(search.has("kind")).toBe(false);
    expect(search.get("needs")).toBe("input");
    expect(readSavedTicketFilters(STORAGE)).toEqual({
      owners: [],
      needs: "input",
      kind: undefined,
    });
  };
  expectNeedsOnly();
  view.unmount();
  view.client.clear();
  localStorage.setItem(STORAGE, JSON.stringify({ owners: [], kind: "removed", needs: "input" }));
  const second = mount("/board?kind=removed&needs=input", undefined, { settings: true });
  await waitFor(() =>
    expect(new URLSearchParams(screen.getByTestId("location").textContent!).has("kind")).toBe(
      false,
    ),
  );
  await expectStages(2);
  expectNeedsOnly();
  second.client.clear();
});

it("refuses an unmarked stage list without rendering its other-kind ticket and refreshes settings", async () => {
  const requests = serve(
    () => tickets,
    (url) => {
      if (url.pathname === `${BASE}/factory`) return settingsReply(kinds);
      if (url.pathname === `${BASE}/tickets` && url.searchParams.has("kind"))
        return Response.json({
          data: [{ ...tickets[2], title: "Unfiltered reply ticket" }],
          next_cursor: null,
        });
      return undefined;
    },
  );
  const { client } = mount("/board?kind=bug", undefined, { settings: true, appDefaults: true });
  await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(stages.length));
  expect(screen.queryByText("Unfiltered reply ticket")).toBeNull();
  expect(screen.queryAllByTestId("factory-ticket-card")).toEqual([]);
  await waitFor(() => expect(client.isFetching()).toBe(0));
  // A refusal isn't retried: one list read per stage.
  expect(
    requests.filter((url) => url.pathname === `${BASE}/tickets` && url.searchParams.has("kind")),
  ).toHaveLength(stages.length);
  await waitFor(() =>
    expect(requests.filter((url) => url.pathname === `${BASE}/factory`)).toHaveLength(2),
  );
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).get("kind")).toBe("bug");
  client.clear();
});

it("normalizes Owner and Kind on arrival while keeping Needs in the URL and saved choice", async () => {
  const requests = serve();
  localStorage.setItem(STORAGE, JSON.stringify({ owners: [VIEWER], kind: "bug", needs: "input" }));
  const { client } = mount("/board?kind=bug&owner=viewer%40example.com&needs=input");
  await expectStages(2);
  expect(screen.getByRole("button", { name: "Filter tickets, 2 applied" })).toBeVisible();
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).toString()).toBe(
    "needs=input&owner=viewer%40example.com",
  );
  expect(readSavedTicketFilters(STORAGE)).toEqual({
    owners: [VIEWER],
    needs: "input",
    kind: undefined,
  });
  expect(requests.filter((url) => url.searchParams.has("kind"))).toEqual([]);
  await openFilters();
  expect(
    screen.getByRole("menuitem", { name: /Clear the Owner filter to filter by kind/ }),
  ).toHaveAttribute("aria-disabled", "true");
  await closeMenu();
  fireEvent.click(screen.getByRole("link", { name: "Leave" }));
  await screen.findByText("Away");
  fireEvent.click(screen.getByRole("link", { name: "Return" }));
  await expectStages(2);
  expect(new URLSearchParams(screen.getByTestId("location").textContent!).toString()).toBe(
    "needs=input&owner=viewer%40example.com",
  );
  client.clear();
});

it.each([409, 422])(
  "refreshes settings for ungrouped Kind counts refused with %s and recovers headings",
  async (status) => {
    let refused = true;
    let rows = tickets;
    const requests = serve(
      () => rows,
      (url) => {
        if (url.pathname === `${BASE}/factory`) return settingsReply(kinds);
        if (url.pathname.endsWith("/counts") && refused)
          return Response.json({ error: { message: "Kind unavailable" } }, { status });
        return undefined;
      },
    );
    const { client } = mount("/board?kind=bug", undefined, { settings: true, appDefaults: true });
    const settingsReads = () => requests.filter((url) => url.pathname.endsWith("/factory")).length;
    const countsReads = () => requests.filter((url) => url.pathname.endsWith("/counts")).length;
    await waitFor(() => expect(settingsReads()).toBe(2));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(countsReads()).toBe(1);
    expect(screen.getAllByTestId("factory-ticket-card")).toHaveLength(4);
    for (const stage of stages)
      expect(
        within(screen.getByRole("region", { name: stage.name })).getByRole("heading"),
      ).toHaveTextContent(new RegExp(`^${stage.name}$`));
    refused = false;
    await act(() => client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT) }));
    await expectStages(2);
    refused = true;
    const beforeFailedRefresh = countsReads();
    await act(() => client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT) }));
    await waitFor(() => expect(settingsReads()).toBe(3));
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(countsReads() - beforeFailedRefresh).toBe(1);
    await expectStages(2);
    refused = false;
    rows = tickets.filter((ticket) => ticket.kind === "bug" && ticket.needsInput);
    await act(() => client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT) }));
    await expectStages(1);
    expect(screen.queryByText("Open work 2")).toBeNull();
    expect(settingsReads()).toBe(3);
    client.clear();
  },
);

async function openSort() {
  fireEvent.keyDown(screen.getByRole("button", { name: /^Sort/ }), { key: "ArrowDown" });
  return screen.findByRole("menuitemradio", { name: "Priority" });
}

it.each([
  { name: "Defect", kind: "bug", count: 2, needs: false },
  { name: "No kind", kind: "", count: 1, needs: false },
  { name: "Defect", kind: "bug", count: 1, needs: true },
])(
  "suspends Priority for $name with Needs=$needs and restores it after clearing",
  async ({ name, kind, count, needs }) => {
    const requests = serve(() => tickets.map((ticket) => ({ ...ticket, priority: 1 })));
    const { client } = mount();
    await expectStages(3);
    fireEvent.click(await openSort());
    await screen.findByRole("button", { name: "Sort: Priority" });
    if (needs) await toggle("Ticket action", "Needs input");
    const start = requests.length;
    await toggle("Kind", name);
    await expectStages(count);
    expect(await openSort()).toHaveAttribute("aria-disabled", "true");
    expect(
      screen.getByText(
        needs
          ? "Clear the Kind and Needs filters to sort by priority"
          : "Clear the Kind filter to sort by priority",
      ),
    ).toBeVisible();
    await closeMenu();
    await waitFor(() => expect(client.isFetching()).toBe(0));
    const filtered = requests.slice(start);
    const lists = filtered.filter((url) => url.pathname === `${BASE}/tickets`);
    expect(lists).toHaveLength(stages.length);
    expect(
      lists.every((url) => url.searchParams.get("kind") === kind && !url.searchParams.has("order")),
    ).toBe(true);
    expect(filtered.filter((url) => url.pathname.endsWith("/read-state"))).toEqual([]);
    await toggle("Kind", name);
    if (needs) await toggle("Ticket action", "Needs input");
    await screen.findByRole("button", { name: "Sort: Priority" });
    await expectStages(3);
    await waitFor(() => expect(client.isFetching()).toBe(0));
    for (const stage of stages) {
      const last = requests
        .filter(
          (url) =>
            url.pathname === `${BASE}/tickets` && url.searchParams.get("stage_id") === stage.id,
        )
        .at(-1)!;
      expect([
        last.searchParams.get("order"),
        last.searchParams.has("kind"),
        last.searchParams.has("after"),
      ]).toEqual(["priority", false, false]);
    }
    client.clear();
  },
);

it.each([
  { source: "URL", kind: "bug", count: 2 },
  { source: "URL", kind: "", count: 1 },
  { source: "remembered", kind: "bug", count: 2 },
  { source: "remembered", kind: "", count: 1 },
])(
  "never sends priority on the first board load with $source Kind '$kind'",
  async ({ source, kind, count }) => {
    const requests = serve(() => tickets.map((ticket) => ({ ...ticket, priority: 2 })));
    localStorage.setItem(STORAGE, JSON.stringify({ owners: [], kind }));
    const { client } = mount(source === "URL" ? `/board?kind=${kind}` : "/away");
    if (source === "remembered")
      await userEvent.click(screen.getByRole("link", { name: "Return" }));
    await expectStages(count);
    expect(await openSort()).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByText("Clear the Kind filter to sort by priority")).toBeVisible();
    await closeMenu();
    await waitFor(() => expect(client.isFetching()).toBe(0));
    const lists = requests.filter((url) => url.pathname === `${BASE}/tickets`);
    expect(lists).toHaveLength(stages.length);
    expect(
      lists.every((url) => url.searchParams.get("kind") === kind && !url.searchParams.has("order")),
    ).toBe(true);
    expect(requests.filter((url) => url.pathname.endsWith("/read-state"))).toEqual([]);
    client.clear();
  },
);
