import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { ProjectHomePage } from "@/pages/ProjectHomePage";
import { eventSummary } from "./FactoryTicketPanel";
import { useProjectBoardSearchStore } from "./ProjectHomeHeader";

vi.mock("@/shell/Sidebar", () => ({ useProjectFolderMenu: vi.fn() }));
vi.mock("@/shell/NewChatDialog", () => ({ NewChatLandingScreen: () => null }));
vi.mock("@/projectHome/ProjectKanbanBoard", () => ({
  ProjectKanbanBoard: () => <p data-testid="sessions-board">Sessions</p>,
}));

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const TICKET_ID = "fedcba9876543210fedcba9876543210";
const NEW_TICKET_ID = "aaaaaaaaaaaaaaaabbbbbbbbbbbbbbbb";
// Every Factory route a project home could call; none may be called while it's off.
const FACTORY_ROUTE = /\/factory\b|\/tickets\b|\/read-state\b/;

interface Recorded {
  method: string;
  path: string;
  body: unknown;
}

type Reply = [status: number, body: unknown];

function ticket(overrides: Record<string, unknown> = {}) {
  return {
    id: TICKET_ID,
    project_id: PROJECT_ID,
    title: "Fix the login redirect",
    description: "It loops after sign-in.",
    stage_id: "open",
    labels: [],
    related_ids: [],
    latest_update: "Looking into it",
    requested_by: "owner@example.com",
    comment_count: 1,
    last_position: 1,
    created_at: 1_700_000_000,
    updated_at: 1_700_000_100,
    ask: null,
    ...overrides,
  };
}

const events = [
  {
    id: "event-0",
    ticket_id: TICKET_ID,
    position: 0,
    kind: "created",
    user_id: "owner@example.com",
    session_id: null,
    payload: { title: "Fix the login redirect" },
    created_at: 1_700_000_000,
  },
  {
    id: "event-1",
    ticket_id: TICKET_ID,
    position: 1,
    kind: "comment",
    user_id: "owner@example.com",
    session_id: null,
    payload: { text: "Seen on staging too.", audience: "human" },
    created_at: 1_700_000_100,
  },
];

/**
 * A server for one project named Payments. `owned` lists it among the caller's own
 * projects with *optedIn* as its opt-in; otherwise it's shared with the caller at
 * *level*. `override` answers a request first.
 */
function serve({
  owned,
  optedIn = true,
  level,
  override,
}: {
  owned: boolean;
  optedIn?: boolean;
  level: number;
  override?: (method: string, path: string, body: unknown, url: URL) => Reply | undefined;
}): Recorded[] {
  const recorded: Recorded[] = [];
  const settings = {
    project_id: PROJECT_ID,
    enabled: true,
    mandate: "",
    stages: {
      stages: [
        { id: "open", name: "Open", is_complete: false },
        { id: "done", name: "Done", is_complete: true },
      ],
      initial_stage_id: "open",
    },
    permission_level: level,
  };
  const list = (data: unknown[]) => ({ object: "list", data, next_cursor: null });
  function answer(method: string, url: URL, body: unknown): Reply {
    const path = url.pathname;
    const fromOverride = override?.(method, path, body, url);
    if (fromOverride) return fromOverride;
    const project = `/v1/projects/${PROJECT_ID}`;
    const stage = url.searchParams.get("stage_id");
    if (path === "/v1/sessions/projects") {
      return [200, owned ? [{ id: PROJECT_ID, name: "Payments" }] : []];
    }
    if (path === "/v1/factory/shared-projects") {
      return [
        200,
        list(
          owned
            ? []
            : [
                {
                  id: PROJECT_ID,
                  name: "Payments",
                  config: {},
                  shared: true,
                  permission_level: level,
                },
              ],
        ),
      ];
    }
    if (path === project) {
      return [200, { id: PROJECT_ID, name: "Payments", config: { factory: { enabled: optedIn } } }];
    }
    if (path === `${project}/factory`) return optedIn ? [200, settings] : [404, {}];
    if (path === `${project}/tickets/summary`) {
      return [200, { stages: [{ id: "open", name: "Open", count: 1, more: false }] }];
    }
    if (path === `${project}/tickets` && method === "GET") {
      return [200, list(stage === "open" ? [ticket()] : [])];
    }
    if (path === `${project}/read-state`) {
      return [
        200,
        list(
          stage === "open"
            ? [{ ticket_id: TICKET_ID, last_position: 1, seen_position: null, unread: true }]
            : [],
        ),
      ];
    }
    if (path === `${project}/tickets` && method === "POST") {
      return [200, ticket({ id: NEW_TICKET_ID, ...(body as object), comment_count: 0 })];
    }
    const ticketMatch = new RegExp(`^${project}/tickets/([0-9a-f]+)(/.*)?$`).exec(path);
    if (ticketMatch) {
      const [, id, rest = ""] = ticketMatch;
      if (rest === "") return [200, ticket({ id })];
      if (rest === "/events") return [200, list(id === TICKET_ID ? events : [])];
      if (rest === "/sessions") return [200, list([])];
      if (rest === "/seen") return [200, { ticket_id: id, seen_position: 1 }];
      if (rest === "/comments") {
        return [200, { ticket: ticket({ id }), comment: { ...events[1], position: 2 } }];
      }
    }
    return [404, { error: { code: "not_found", message: "Not found." } }];
  }
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      recorded.push({ method, path: `${url.pathname}${url.search}`, body });
      const [status, reply] = answer(method, url, body);
      return new Response(JSON.stringify(reply), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return recorded;
}

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
}

function renderHome(factory: boolean, entry = "/projects/Payments") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { factory } }}>
        <MemoryRouter initialEntries={[entry]}>
          <Routes>
            <Route path="/projects/:projectName" element={<ProjectHomePage />} />
          </Routes>
          <LocationProbe />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return client;
}

function factoryRequests(recorded: Recorded[]): string[] {
  return recorded.map((request) => request.path).filter((path) => FACTORY_ROUTE.test(path));
}

async function openTicketCard() {
  const lane = await screen.findByRole("region", { name: "Open" });
  const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
  expect(card).toHaveTextContent("Unread");
  fireEvent.click(card);
  return screen.findByTestId("factory-ticket-panel");
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Factory project home gate", () => {
  it("keeps the sessions board and makes no Factory request while the flag is off", async () => {
    const recorded = serve({ owned: true, level: LEVEL_MANAGE });
    renderHome(false);
    expect(screen.getByTestId("sessions-board")).toBeInTheDocument();
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    expect(factoryRequests(recorded)).toEqual([]);
    expect(screen.queryByTestId("factory-ticket-board")).toBeNull();
  });

  it("keeps the sessions board when the project hasn't turned Factory on", async () => {
    const recorded = serve({ owned: true, optedIn: false, level: LEVEL_MANAGE });
    renderHome(true);
    expect(await screen.findByTestId("sessions-board")).toBeInTheDocument();
    // Only settings are probed; a server 404 keeps ticket requests disabled.
    expect(factoryRequests(recorded)).toEqual([`/v1/projects/${PROJECT_ID}/factory`]);
    expect(screen.queryByTestId("factory-ticket-board")).toBeNull();
  });

  it("shows the ticket board for an owner's project that has Factory on", async () => {
    serve({ owned: true, level: LEVEL_MANAGE });
    renderHome(true);
    expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
    expect(screen.queryByTestId("sessions-board")).toBeNull();
    expect(await screen.findByRole("region", { name: "Done" })).toHaveTextContent("No tickets");
  });
});

describe("Factory ticket board levels", () => {
  it("shows a Viewer the board and the ticket read-only, and marks what they read", async () => {
    const recorded = serve({ owned: false, level: LEVEL_READ });
    renderHome(true);
    const panel = await openTicketCard();
    expect(await within(panel).findByText("Seen on staging too.")).toBeInTheDocument();
    expect(within(panel).getByText("It loops after sign-in.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /New ticket/ })).toBeNull();
    expect(within(panel).queryByRole("textbox", { name: "Comment" })).toBeNull();
    expect(within(panel).queryByRole("combobox", { name: "Stage" })).toBeNull();
    expect(within(panel).queryByRole("button", { name: "Edit" })).toBeNull();
    await waitFor(() =>
      expect(recorded).toContainEqual({
        method: "POST",
        path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}/seen`,
        body: { position: 1 },
      }),
    );
    expect(recorded.filter((request) => request.method !== "GET").map((r) => r.path)).toEqual([
      `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}/seen`,
    ]);
    // Reading it clears its card's unread dot.
    const lane = screen.getByRole("region", { name: "Open" });
    await waitFor(() =>
      expect(
        within(lane).getByRole("link", { name: /Fix the login redirect/ }),
      ).not.toHaveTextContent("Unread"),
    );
  });

  it.each([
    { name: "Editor", owned: false, level: LEVEL_EDIT },
    { name: "Manager", owned: false, level: LEVEL_MANAGE },
    { name: "owner", owned: true, level: LEVEL_MANAGE },
  ])("lets the $name file a ticket and comment on it", async ({ owned, level }) => {
    const recorded = serve({ owned, level });
    renderHome(true);
    fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "Add an audit log" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
      target: { value: "Record who changed what." },
    });
    fireEvent.click(screen.getByRole("button", { name: "File ticket" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${NEW_TICKET_ID}`),
    );
    expect(recorded).toContainEqual({
      method: "POST",
      path: `/v1/projects/${PROJECT_ID}/tickets`,
      body: { title: "Add an audit log", description: "Record who changed what." },
    });

    const panel = await screen.findByTestId("factory-ticket-panel");
    fireEvent.change(await within(panel).findByRole("textbox", { name: "Comment" }), {
      target: { value: "Starting on this." },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Comment" }));
    await waitFor(() =>
      expect(recorded).toContainEqual({
        method: "POST",
        path: `/v1/projects/${PROJECT_ID}/tickets/${NEW_TICKET_ID}/comments`,
        body: { text: "Starting on this." },
      }),
    );
    await waitFor(() =>
      expect(within(panel).getByRole("textbox", { name: "Comment" })).toHaveValue(""),
    );
    expect(within(panel).queryByRole("alert")).toBeNull();
  });

  it("shows a write the server refuses as an inline error", async () => {
    serve({
      owned: false,
      level: LEVEL_EDIT,
      override: (method, path) =>
        method === "POST" && path.endsWith("/comments")
          ? [
              403,
              { error: { code: "forbidden", message: "This needs Editor access to the project" } },
            ]
          : method === "PATCH"
            ? [
                409,
                {
                  error: {
                    code: "conflict",
                    message: "This ticket has reached its activity limit",
                  },
                },
              ]
            : undefined,
    });
    renderHome(true);
    const panel = await openTicketCard();
    fireEvent.change(await within(panel).findByRole("textbox", { name: "Comment" }), {
      target: { value: "Can I still comment?" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Comment" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      "You can't do this: This needs Editor access to the project",
    );
    // The draft survives the refusal.
    expect(within(panel).getByRole("textbox", { name: "Comment" })).toHaveValue(
      "Can I still comment?",
    );

    fireEvent.change(within(panel).getByRole("combobox", { name: "Stage" }), {
      target: { value: "done" },
    });
    await waitFor(() =>
      expect(
        within(panel)
          .getAllByRole("alert")
          .map((alert) => alert.textContent),
      ).toContain("Not saved: This ticket has reached its activity limit"),
    );
    expect(screen.getByTestId("factory-ticket-board")).toBeInTheDocument();
  });
});

describe("Factory board cursor and draft handling", () => {
  it("finds a shared project beyond the first page", async () => {
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      override: (_method, path, _body, url) => {
        if (path !== "/v1/factory/shared-projects") return;
        return [
          200,
          url.searchParams.has("after")
            ? { data: [{ id: PROJECT_ID, name: "Payments" }], next_cursor: null }
            : { data: [], next_cursor: "shared-next" },
        ];
      },
    });
    renderHome(true);
    expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
    expect(recorded.map((request) => request.path)).toContain(
      "/v1/factory/shared-projects?after=shared-next&limit=200",
    );
  });

  it("shows settings failures with retry instead of the sessions fallback", async () => {
    let unavailable = true;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) =>
        path.endsWith("/factory") && unavailable
          ? [500, { error: { message: "Unavailable" } }]
          : undefined,
    });
    renderHome(true);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load");
    expect(screen.queryByTestId("sessions-board")).toBeNull();
    unavailable = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
  });

  it("keeps a title draft through a stage change and saves it", async () => {
    let current = ticket();
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path, body) => {
        if (path !== `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`) return;
        if (method === "PATCH") current = { ...current, ...(body as object) };
        return [200, current];
      },
    });
    renderHome(true);
    const panel = await openTicketCard();
    fireEvent.click(await within(panel).findByRole("button", { name: "Edit" }));
    fireEvent.change(within(panel).getByRole("textbox", { name: "Title" }), {
      target: { value: "Keep my title draft" },
    });
    fireEvent.change(within(panel).getByRole("combobox", { name: "Stage" }), {
      target: { value: "done" },
    });
    await waitFor(() =>
      expect(within(panel).getByRole("combobox", { name: "Stage" })).toHaveValue("done"),
    );
    expect(within(panel).getByRole("textbox", { name: "Title" })).toHaveValue(
      "Keep my title draft",
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(within(panel).queryByRole("textbox", { name: "Title" })).toBeNull());
    expect(recorded).toContainEqual({
      method: "PATCH",
      path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
      body: { title: "Keep my title draft", description: "It loops after sign-in." },
    });
  });

  it("pages linked sessions without dropping the earlier links", async () => {
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      override: (_method, path, _body, url) => {
        if (!path.endsWith("/sessions")) return;
        return [
          200,
          url.searchParams.has("after")
            ? {
                data: [{ session_id: "second-session", involvement: "Second session" }],
                next_cursor: null,
              }
            : {
                data: [{ session_id: "first-session", involvement: "First session" }],
                next_cursor: "sessions-next",
              },
        ];
      },
    });
    renderHome(true);
    const panel = await openTicketCard();
    expect(await within(panel).findByRole("link", { name: "First session" })).toHaveAttribute(
      "href",
      "/c/first-session",
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Load more linked sessions" }));
    expect(await within(panel).findByRole("link", { name: "Second session" })).toHaveAttribute(
      "href",
      "/c/second-session",
    );
    expect(within(panel).getByRole("link", { name: "First session" })).toBeInTheDocument();
    expect(recorded.map((request) => request.path)).toContain(
      `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}/sessions?after=sessions-next&limit=50`,
    );
  });

  it("searches tickets and follows the server search cursor", async () => {
    const recorded = serve({
      owned: true,
      level: LEVEL_READ,
      override: (_method, path, _body, url) => {
        if (!path.endsWith("/tickets/search")) return;
        return [
          200,
          url.searchParams.has("after")
            ? {
                data: [ticket({ id: NEW_TICKET_ID, title: "Other login redirect" })],
                next_cursor: null,
              }
            : { data: [ticket()], next_cursor: "search-next" },
        ];
      },
    });
    renderHome(true);
    await screen.findByTestId("factory-ticket-board");
    act(() => useProjectBoardSearchStore.getState().setQuery("login redirect"));
    fireEvent.click(await screen.findByRole("button", { name: "Search more tickets" }));
    expect(await screen.findByRole("link", { name: /Other login redirect/ })).toBeInTheDocument();
    expect(recorded.map((request) => request.path)).toContain(
      `/v1/projects/${PROJECT_ID}/tickets/search?q=login+redirect&after=search-next`,
    );
  });
});

describe("Factory board background refresh", () => {
  it.each([
    { resource: "settings", owned: true },
    { resource: "projects", owned: true },
    { resource: "settings", owned: false },
    { resource: "projects", owned: false },
    { resource: "shared", owned: false },
  ])(
    "preserves a comment draft on a transient $resource failure (owned=$owned)",
    async ({ resource, owned }) => {
      let unavailable = false;
      serve({
        owned,
        level: LEVEL_EDIT,
        override: (_method, path) =>
          unavailable &&
          path ===
            (resource === "settings"
              ? `/v1/projects/${PROJECT_ID}/factory`
              : resource === "shared"
                ? "/v1/factory/shared-projects"
                : "/v1/sessions/projects")
            ? [500, { error: { message: "Temporarily unavailable" } }]
            : undefined,
      });
      const client = renderHome(true);
      const panel = await openTicketCard();
      const draft = await within(panel).findByRole("textbox", { name: "Comment" });
      fireEvent.change(draft, { target: { value: "Keep this unsent comment" } });
      unavailable = true;
      await act(async () => {
        await client.invalidateQueries({
          queryKey:
            resource === "settings"
              ? factoryKeys.settings(PROJECT_ID)
              : resource === "shared"
                ? ["factory-shared-project"]
                : ["projects"],
        });
      });
      expect(screen.getByRole("textbox", { name: "Comment" })).toBe(draft);
      expect(draft).toHaveValue("Keep this unsent comment");
    },
  );

  it.each([403, 404])("removes the board when settings refetch returns %s", async (status) => {
    let denied = false;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) =>
        denied && path.endsWith("/factory")
          ? [status, { error: { message: "No access" } }]
          : undefined,
    });
    const client = renderHome(true);
    await openTicketCard();
    denied = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    await waitFor(() => expect(screen.queryByTestId("factory-ticket-board")).toBeNull());
    expect(screen.queryByRole("textbox", { name: "Comment" })).toBeNull();
    if (status === 404) expect(screen.getByTestId("sessions-board")).toBeInTheDocument();
    else expect(screen.getByRole("alert")).toBeInTheDocument();
  });
});

describe("Factory board retained state", () => {
  it("keeps a legacy own project instead of selecting a shared project with the same name", async () => {
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      override: (_method, path) =>
        path === "/v1/sessions/projects" ? [200, [{ id: null, name: "Payments" }]] : undefined,
    });
    renderHome(true);
    expect(await screen.findByTestId("sessions-board")).toBeInTheDocument();
    expect(factoryRequests(recorded)).toEqual([]);
  });

  it("keeps ticket cards readable when read markers fail", async () => {
    serve({
      owned: true,
      level: LEVEL_READ,
      override: (_method, path) => (path.endsWith("/read-state") ? [500, {}] : undefined),
    });
    renderHome(true);
    expect(await screen.findByRole("link", { name: /Fix the login redirect/ })).toBeInTheDocument();
  });

  it("keeps loaded cards on a failed lane refresh", async () => {
    let unavailable = false;
    serve({
      owned: true,
      level: LEVEL_READ,
      override: (_method, path) =>
        unavailable && path.endsWith("/tickets") ? [500, {}] : undefined,
    });
    const client = renderHome(true);
    const card = await screen.findByRole("link", { name: /Fix the login redirect/ });
    unavailable = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT_ID) });
    });
    expect(screen.getByRole("link", { name: /Fix the login redirect/ })).toBe(card);
  });

  it("keeps Escape inside a comment draft, and closes the panel when pressed outside text entry", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true);
    const panel = await openTicketCard();
    const draft = await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.change(draft, { target: { value: "Keep this draft" } });
    fireEvent.keyDown(draft, { key: "Escape" });
    expect(draft).toHaveValue("Keep this draft");
    expect(screen.getByTestId("factory-ticket-panel")).toBe(panel);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
  });
});

describe("ticket update activity summaries", () => {
  it.each([
    { payload: { stage: { name: "Done" } }, expected: "moved it to Done" },
    {
      payload: { changes: { title: "New title", description: "More context" } },
      expected: "changed the title, description",
    },
    { payload: {}, expected: "updated the ticket" },
  ])("describes $expected", ({ payload, expected }) => {
    expect(eventSummary({ ...events[0], kind: "updated", payload })).toBe(expected);
  });
});
