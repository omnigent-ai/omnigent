import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Toaster, toast } from "sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { LEVEL_MANAGE } from "@/lib/permissionsApi";
import { factoryKeys, setHomeSpace } from "@/lib/factoryApi";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import type * as ConversationsModule from "@/hooks/useConversations";
import type * as MobileViewportModule from "@/hooks/useIsMobileViewport";
import type { Space } from "@/spaces/api/spaceApi";
import { spaceKey } from "@/spaces/ui/spaceQueries";
import { FactoryProjectGate } from "./FactoryTicketBoard";
import { FactoryHomeSpaceDialog } from "./FactoryHomeSpaceDialog";
import { suggestableHomeSpace } from "./FactoryHomeSpaceNotice";
import { queueProjectSetup, resetSetupRunsForTesting } from "./FactorySetupProject";
import { FactoryProjectHomeSpace } from "./FactoryProjectHomeSpace";
import { ProjectHomeTitle } from "./ProjectHomeHeader";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const PROJECT = `/v1/projects/${PROJECT_ID}`;

const ownership = vi.hoisted(() => ({ owned: true, real: false }));
const actions = vi.hoisted(() => ({
  openRename: () => undefined,
  openSettings: () => undefined,
  openDelete: () => undefined,
  onMenuOpen: () => undefined,
  onMenuClose: () => undefined,
  onCloseAutoFocus: () => undefined,
}));

vi.mock("@/hooks/useIsMobileViewport", async (importOriginal) => ({
  ...(await importOriginal<typeof MobileViewportModule>()),
  useIsMobileViewport: () => false,
}));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "owner@example.com" }));
vi.mock("@/hooks/useConversations", async (importOriginal) => {
  const actual = await importOriginal<typeof ConversationsModule>();
  return {
    ...actual,
    // The refresh cases read the real hook against the stubbed HTTP list; the rest fake it.
    useProjects: (...args: Parameters<typeof actual.useProjects>) =>
      ownership.real
        ? actual.useProjects(...args)
        : {
            data: ownership.owned ? [{ id: PROJECT_ID, name: "Payments" }] : [],
            isPending: false,
            isSuccess: true,
          },
    useProjectConfig: () => ({ data: {} }),
  };
});
vi.mock("@/components/ProjectIconPicker", () => ({ ProjectLandingIcon: () => null }));
vi.mock("@/shell/Sidebar", () => ({ useProjectFolderMenu: () => ({ actions, dialogs: null }) }));
vi.mock("@/spaces/ui/SpaceView", () => ({
  SpaceView: ({
    space,
    renderToolbar,
    ticketsProject,
    ticketsViewerId,
  }: {
    space: Space;
    renderToolbar: (commentsButton: React.ReactNode) => React.ReactNode;
    ticketsProject?: { id: string; name: string };
    ticketsViewerId?: string | null;
  }) => {
    const [draft, setDraft] = useState("");
    return (
      <div
        data-testid="mock-space-view"
        data-space-id={space.id}
        data-tickets-project={JSON.stringify(ticketsProject ?? null)}
        data-tickets-viewer={JSON.stringify(ticketsViewerId ?? null)}
      >
        <div role="toolbar">{renderToolbar(<button type="button">Comments</button>)}</div>
        <div>Space content for {space.name}</div>
        <input
          aria-label="Space draft"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
        />
      </div>
    );
  },
}));

function makeSpace(id: string, name: string, overrides: Partial<Space> = {}): Space {
  return {
    id,
    name,
    owner_id: "owner@example.com",
    viewer_id: "owner@example.com",
    published_revision: "rev1",
    version: "1",
    permissions: { read: true, write_data: true, publish: true, manage: true },
    share_mode: "space",
    ...overrides,
  };
}

function serverInfo({ spaces = true }: { spaces?: boolean } = {}) {
  return {
    ...FALLBACK_SERVER_INFO,
    factory_available: true,
    features: {
      ...FALLBACK_SERVER_INFO.features,
      factory: true,
      spaces,
    },
  };
}

function stubServer({
  homeSpaceId,
  mandate = "",
  betaAvailable = true,
  omitHomeSpaceField = false,
  refusesExpectedHomeSpace = false,
  refusesRequireNoHomeSpace = false,
  spaces = [
    makeSpace("overview_1", "Project Overview"),
    makeSpace("tpl_1", "Template Blueprint", { share_mode: "template" }),
    makeSpace("ops_2", "Ops Board"),
  ],
  missingSpaceIds = new Set<string>(),
  identitiesGate = null,
  proposalsGate = null,
  leadSessionGate = null,
  identities = [],
  suggestionId = null,
  suggestionDismissed = false,
}: {
  homeSpaceId: string | null;
  suggestionId?: string | null;
  suggestionDismissed?: boolean;
  identities?: Record<string, unknown>[];
  identitiesGate?: Promise<void> | null;
  proposalsGate?: Promise<void> | null;
  leadSessionGate?: Promise<void> | null;
  mandate?: string;
  betaAvailable?: boolean;
  omitHomeSpaceField?: boolean;
  refusesExpectedHomeSpace?: boolean;
  refusesRequireNoHomeSpace?: boolean;
  spaces?: Space[];
  missingSpaceIds?: Set<string>;
}) {
  const state = {
    homeSpaceId,
    suggestionId,
    suggestionDismissed,
    spaceStatusOverride: null as number | null,
    saveGate: null as Promise<void> | null,
    nextSaveError: null as string | null,
    nextSaveStatus: 503,
    requests: [] as { method: string; path: string; body: unknown }[],
  };
  const settings = () => ({
    project_id: PROJECT_ID,
    enabled: true,
    beta_available: betaAvailable,
    mandate,
    stages: { stages: [{ id: "open", name: "Open" }] },
    permission_level: LEVEL_MANAGE,
    ...(ownership.owned
      ? {
          board_readers: [],
          ...(omitHomeSpaceField
            ? {}
            : {
                home_space_id: state.homeSpaceId,
                home_space_suggestion_id: state.suggestionId,
                home_space_suggestion_dismissed: state.suggestionDismissed,
              }),
        }
      : // A member's response carries the field too; only the owner condition keeps it quiet.
        omitHomeSpaceField
        ? {}
        : { home_space_id: null }),
  });

  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      state.requests.push({ method, path: url.pathname, body });

      if (url.pathname === "/v1/factory/shared-projects" && method === "GET") {
        return Response.json({
          data: ownership.owned ? [] : [{ id: PROJECT_ID, name: "Payments" }],
          next_cursor: null,
        });
      }
      if (url.pathname === "/v1/sessions/projects" && method === "GET") {
        return Response.json(ownership.owned ? [{ id: PROJECT_ID, name: "Payments" }] : []);
      }
      if (url.pathname === `${PROJECT}/factory` && method === "GET") {
        return Response.json(settings());
      }
      if (url.pathname === `${PROJECT}/factory/settings` && method === "PATCH") {
        if (state.saveGate) await state.saveGate;
        if (state.nextSaveError !== null) {
          const message = state.nextSaveError;
          state.nextSaveError = null;
          const status = state.nextSaveStatus;
          const code = status === 409 ? "conflict" : "UNAVAILABLE";
          return Response.json({ error: { code, message } }, { status });
        }
        const patch = body as {
          home_space_id?: string | null;
          expected_home_space_id?: string | null;
          require_no_home_space?: boolean;
          home_space_suggestion_dismissed?: boolean;
        };
        if (refusesRequireNoHomeSpace && "require_no_home_space" in patch) {
          return Response.json(
            { detail: [{ type: "extra_forbidden", loc: ["body", "require_no_home_space"] }] },
            { status: 422 },
          );
        }
        if (refusesExpectedHomeSpace && "expected_home_space_id" in patch) {
          return Response.json(
            { detail: [{ type: "extra_forbidden", loc: ["body", "expected_home_space_id"] }] },
            { status: 422 },
          );
        }
        if (
          (patch.expected_home_space_id !== undefined &&
            patch.expected_home_space_id !== state.homeSpaceId) ||
          (patch.require_no_home_space === true && state.homeSpaceId !== null)
        ) {
          return Response.json(
            {
              error: {
                code: "conflict",
                message: "The Home space changed.",
                details: { home_space_id: state.homeSpaceId },
              },
            },
            { status: 409 },
          );
        }
        if ("home_space_id" in patch) state.homeSpaceId = patch.home_space_id ?? null;
        // Like the server, linking a Home space clears the suggestion.
        if (state.homeSpaceId !== null) state.suggestionId = null;
        if (patch.home_space_suggestion_dismissed === true) state.suggestionDismissed = true;
        return Response.json(settings());
      }
      if (url.pathname === `${PROJECT}/tickets/summary` && method === "GET") {
        return Response.json({ stages: [{ id: "open", count: 0, exact: true }] });
      }
      if (url.pathname === `${PROJECT}/tickets` && method === "GET") {
        return Response.json({ data: [], next_cursor: null });
      }
      if (url.pathname === "/v1/sessions/lead-1" && leadSessionGate) await leadSessionGate;
      if (url.pathname === `${PROJECT}/identities` && method === "GET") {
        if (identitiesGate) await identitiesGate;
        return Response.json({ data: identities, next_cursor: null });
      }
      // The owner's ⋯ menu counts waiting mandate proposals; none wait here.
      if (url.pathname === `${PROJECT}/factory/mandate-proposals` && method === "GET") {
        if (proposalsGate) await proposalsGate;
        return Response.json({ items: [], next_cursor: null });
      }
      if (url.pathname.endsWith("/spend") && method === "GET") {
        return Response.json({
          unit: "micro_usd",
          first_day: 0,
          last_day: 0,
          by_day: [],
          total_micros: 0,
          approximate: false,
          approximation_reasons: [],
        });
      }
      if (url.pathname === `${PROJECT}/tickets/card-status` && method === "POST") {
        return Response.json({ statuses: {} });
      }
      if (url.pathname === "/v1/spaces" && method === "GET") {
        return Response.json({ items: spaces, next_cursor: null });
      }
      const spaceMatch = /^\/v1\/spaces\/([^/]+)$/.exec(url.pathname);
      if (spaceMatch && method === "GET") {
        const id = spaceMatch[1];
        if (state.spaceStatusOverride !== null) {
          return Response.json(
            { error: { code: "UNAVAILABLE", message: "Error" } },
            { status: state.spaceStatusOverride },
          );
        }
        if (missingSpaceIds.has(id)) {
          return Response.json(
            { error: { code: "NOT_FOUND", message: "Not found" } },
            { status: 404 },
          );
        }
        const found = spaces.find((s) => s.id === id);
        if (!found) {
          return Response.json(
            { error: { code: "NOT_FOUND", message: "Not found" } },
            { status: 404 },
          );
        }
        return Response.json(found);
      }
      return Response.json({});
    }),
  );
  return state;
}

function renderWithProviders(
  ui: React.ReactNode,
  {
    initialEntry = "/projects/Payments",
    spaces = true,
  }: { initialEntry?: string; spaces?: boolean } = {},
) {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, retryDelay: 0 },
      mutations: { retry: false },
    },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={serverInfo({ spaces })}>
        <TooltipProvider>
          <MemoryRouter initialEntries={[initialEntry]}>
            <Routes>
              <Route path="/projects/:projectName" element={ui} />
              <Route path="/space/:spaceId" element={<div data-testid="standalone-space" />} />
              <Route path="/space" element={<div data-testid="space-list" />} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

// Waits until every query, including ones a settled query enables, has finished.
async function settleQueries(client: QueryClient, passes = 3): Promise<void> {
  await waitFor(() => expect(client.isFetching()).toBe(0));
  await act(async () => {});
  if (passes > 1) await settleQueries(client, passes - 1);
}

afterEach(() => {
  cleanup();
  toast.dismiss();
  resetSetupRunsForTesting();
  ownership.owned = true;
  ownership.real = false;
  vi.unstubAllGlobals();
});

describe("Factory Home Space", () => {
  describe("Home space suggestion", () => {
    // Ownership decides the suggestion, so these read the real project list over the HTTP fake.
    beforeEach(() => {
      ownership.real = true;
    });

    const board = () => (
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />
    );
    const spaceReads = (server: ReturnType<typeof stubServer>) =>
      server.requests.filter((r) => r.method === "GET" && r.path.startsWith("/v1/spaces"));
    const SUGGESTED = `/v1/spaces/overview_1`;
    const LIST = "/v1/spaces";

    it.each([
      { scenario: "suggested", shown: true, read: true },
      { scenario: "no suggestion", shown: false, read: false },
      { scenario: "viewer", shown: false, read: false },
      { scenario: "linked", shown: false, read: false },
      { scenario: "dismissed", shown: false, read: false },
      { scenario: "spaces off", shown: false, read: false },
      { scenario: "beta off", shown: false, read: false },
      { scenario: "old server", shown: false, read: false },
    ])(
      "offers the recorded suggestion only when eligible ($scenario)",
      async ({ scenario, shown, read }) => {
        ownership.owned = scenario !== "viewer";
        const server = stubServer({
          homeSpaceId: scenario === "linked" ? "ops_2" : null,
          mandate: "Ship the board.",
          betaAvailable: scenario !== "beta off",
          omitHomeSpaceField: scenario === "old server",
          suggestionId: scenario === "no suggestion" ? null : "overview_1",
          suggestionDismissed: scenario === "dismissed",
        });
        const { client } = renderWithProviders(board(), { spaces: scenario !== "spaces off" });
        await screen.findByTestId("factory-ticket-board");
        await settleQueries(client);
        // One lookup of the suggested Space, then the picker's list once the notice shows.
        expect(spaceReads(server).map((r) => r.path)).toEqual(read ? [SUGGESTED, LIST] : []);
        if (shown) {
          const notice = await screen.findByRole("note", { name: "Home space" });
          expect(notice).toHaveTextContent(
            "Project Overview is ready for this project's Home tab.",
          );
          // Choose another opens the existing picker.
          fireEvent.click(within(notice).getByRole("button", { name: "Choose another" }));
          const dialog = await screen.findByTestId("factory-home-space-dialog");
          expect(await within(dialog).findAllByRole("radio")).toHaveLength(2);
          expect(within(dialog).queryByText("Template Blueprint")).not.toBeInTheDocument();
        } else {
          expect(screen.queryByRole("note", { name: "Home space" })).not.toBeInTheDocument();
        }
      },
    );

    it.each(["linked", "conflict"] as const)(
      "links the suggested Space in one click (%s)",
      async (scenario) => {
        const spaces = [makeSpace("overview_1", "Project Overview")];
        const server = stubServer({
          homeSpaceId: null,
          mandate: "Ship the board.",
          spaces,
          suggestionId: "overview_1",
        });
        renderWithProviders(
          <>
            {board()}
            <Toaster />
          </>,
        );
        const notice = await screen.findByRole("note", { name: "Home space" });
        const readsBefore = server.requests.filter((r) => r.path === `${PROJECT}/factory`).length;
        // Another tab links a space it just made before this click lands.
        if (scenario === "conflict") {
          spaces.push(makeSpace("ops_2", "Ops Runbook"));
          server.homeSpaceId = "ops_2";
        }
        fireEvent.click(within(notice).getByRole("button", { name: "Set as Home" }));
        await screen.findByRole("link", { name: "Home" });
        await waitFor(() =>
          expect(screen.queryByRole("note", { name: "Home space" })).not.toBeInTheDocument(),
        );
        expect(server.requests.filter((r) => r.method === "PATCH").map((r) => r.body)).toEqual([
          { home_space_id: "overview_1", require_no_home_space: true },
        ]);
        await waitFor(() =>
          expect(
            server.requests.filter((r) => r.path === `${PROJECT}/factory`).length,
          ).toBeGreaterThan(readsBefore),
        );
        if (scenario === "conflict")
          expect(
            await screen.findByText(
              "The Home space was already set. Showing the current Home space.",
            ),
          ).toBeInTheDocument();
        const nav = screen.getByRole("navigation", { name: "Project views" });
        expect(within(nav).getByRole("link", { name: "Board" })).toHaveAttribute(
          "aria-current",
          "page",
        );
        fireEvent.click(within(nav).getByRole("link", { name: "Home" }));
        const current = scenario === "conflict" ? "ops_2" : "overview_1";
        await waitFor(() =>
          expect(within(nav).getByRole("link", { name: "Home" })).toHaveAttribute(
            "aria-current",
            "page",
          ),
        );
        expect(await screen.findByTestId("mock-space-view")).toHaveAttribute(
          "data-space-id",
          current,
        );
      },
    );

    it("never replaces a Home space through a server that can't check it's empty", async () => {
      const server = stubServer({
        homeSpaceId: null,
        mandate: "Ship the board.",
        suggestionId: "overview_1",
        refusesRequireNoHomeSpace: true,
      });
      renderWithProviders(board());
      const notice = await screen.findByRole("note", { name: "Home space" });
      // Another tab links a Space before the click reaches an older replica.
      server.homeSpaceId = "ops_2";
      fireEvent.click(within(notice).getByRole("button", { name: "Set as Home" }));
      expect(await within(notice).findByRole("alert")).toHaveTextContent(
        "Couldn’t set the Home space",
      );
      expect(server.requests.filter((r) => r.method === "PATCH").map((r) => r.body)).toEqual([
        { home_space_id: "overview_1", require_no_home_space: true },
      ]);
      expect(server.homeSpaceId).toBe("ops_2");
    });

    it("offers Choose another only when the picker has another Space", async () => {
      stubServer({
        homeSpaceId: null,
        mandate: "Ship the board.",
        suggestionId: "overview_1",
        spaces: [
          makeSpace("overview_1", "Project Overview"),
          makeSpace("tpl_1", "Template Blueprint", { share_mode: "template" }),
        ],
      });
      const { client } = renderWithProviders(board());
      const notice = await screen.findByRole("note", { name: "Home space" });
      await settleQueries(client);
      expect(within(notice).getByRole("button", { name: "Set as Home" })).toBeInTheDocument();
      expect(within(notice).queryByRole("button", { name: /Choose/ })).not.toBeInTheDocument();
    });

    it("hides the notice when a refetch finds the suggested Space gone", async () => {
      const server = stubServer({
        homeSpaceId: null,
        mandate: "Ship the board.",
        suggestionId: "overview_1",
      });
      const { client } = renderWithProviders(board());
      await screen.findByRole("note", { name: "Home space" });
      server.spaceStatusOverride = 404;
      await act(() => client.refetchQueries({ queryKey: spaceKey("overview_1") }));
      await waitFor(() =>
        expect(screen.queryByRole("note", { name: "Home space" })).not.toBeInTheDocument(),
      );
      expect(spaceReads(server).filter((r) => r.path === SUGGESTED)).toHaveLength(2);
    });

    it.each([
      { scenario: "template", overrides: { share_mode: "template" }, offered: false },
      { scenario: "someone else's", overrides: { owner_id: "other@example.com" }, offered: false },
      { scenario: "theirs", overrides: {}, offered: true },
    ] as const)("offers only a Space the owner can link ($scenario)", ({ overrides, offered }) => {
      const space = makeSpace("overview_1", "Project Overview", overrides);
      expect(suggestableHomeSpace(space)).toBe(offered ? space : null);
      expect(suggestableHomeSpace(undefined)).toBeNull();
    });

    it("shows a 409 that isn't about the Home space inline and keeps the notice", async () => {
      const server = stubServer({
        homeSpaceId: null,
        mandate: "Ship the board.",
        suggestionId: "overview_1",
      });
      renderWithProviders(
        <>
          {board()}
          <Toaster />
        </>,
      );
      const notice = await screen.findByRole("note", { name: "Home space" });
      server.nextSaveStatus = 409;
      server.nextSaveError = "This project is being deleted.";
      fireEvent.click(within(notice).getByRole("button", { name: "Set as Home" }));
      const error = await within(notice).findByRole("alert");
      expect(error).toHaveTextContent("Couldn’t set the Home space");
      expect(error).toHaveTextContent("This project is being deleted.");
      expect(
        screen.queryByText("The Home space was already set. Showing the current Home space."),
      ).not.toBeInTheDocument();
      expect(screen.queryByRole("link", { name: "Home" })).not.toBeInTheDocument();
    });

    it("keeps a dismissal on the server, past a reload and a later suggestion", async () => {
      const server = stubServer({
        homeSpaceId: null,
        mandate: "Ship the board.",
        suggestionId: "overview_1",
      });
      const first = renderWithProviders(board());
      fireEvent.click(await screen.findByRole("button", { name: "Dismiss Home space suggestion" }));
      await waitFor(() =>
        expect(screen.queryByRole("note", { name: "Home space" })).not.toBeInTheDocument(),
      );
      expect(server.requests.filter((r) => r.method === "PATCH").map((r) => r.body)).toEqual([
        { home_space_suggestion_dismissed: true },
      ]);
      first.unmount();

      // A fresh page, after the Lead records another Space.
      server.suggestionId = "ops_2";
      server.requests.length = 0;
      const { client } = renderWithProviders(board());
      await screen.findByTestId("factory-ticket-board");
      await settleQueries(client);
      expect(server.requests.some((r) => r.path === `${PROJECT}/identities`)).toBe(true);
      expect(screen.queryByRole("note", { name: "Home space" })).not.toBeInTheDocument();
      expect(spaceReads(server)).toHaveLength(0);

      // The ⋯ menu still links a Home space.
      renderWithProviders(<ProjectHomeTitle projectName="Payments" />);
      fireEvent.pointerDown(
        await screen.findByRole("button", { name: "Project actions for Payments" }),
        { button: 0 },
      );
      expect(await screen.findByTestId("project-home-space")).toBeInTheDocument();
    });

    it("shows a failed dismissal inline and keeps the notice", async () => {
      const server = stubServer({
        homeSpaceId: null,
        mandate: "Ship the board.",
        suggestionId: "overview_1",
      });
      renderWithProviders(board());
      const notice = await screen.findByRole("note", { name: "Home space" });
      server.nextSaveError = "Try again later.";
      fireEvent.click(
        within(notice).getByRole("button", { name: "Dismiss Home space suggestion" }),
      );
      const error = await within(notice).findByRole("alert");
      expect(error).toHaveTextContent("Couldn’t hide the suggestion");
      expect(error).toHaveTextContent("Try again later.");
      expect(server.suggestionDismissed).toBe(false);
    });

    it.each([false, true])(
      "keeps the mandate notice ahead of a Home space suggestion (setup queued: %s)",
      async (setupQueued) => {
        // A queued setup hides the setup prompt before the proposals are read.
        if (setupQueued) queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: "" });
        let releaseProposals = () => {};
        const proposalsGate = new Promise<void>((resolve) => {
          releaseProposals = resolve;
        });
        const server = stubServer({ homeSpaceId: null, proposalsGate, suggestionId: "overview_1" });
        renderWithProviders(board());
        await waitFor(() =>
          expect(
            server.requests.some((r) => r.path === `${PROJECT}/factory/mandate-proposals`),
          ).toBe(true),
        );
        await waitFor(() =>
          expect(server.requests.some((r) => r.path === `${PROJECT}/identities`)).toBe(true),
        );
        await act(async () => {});
        expect(spaceReads(server)).toHaveLength(0);
        releaseProposals();
        expect(await screen.findByRole("note", { name: "Project mandate" })).toBeInTheDocument();
        expect(screen.queryByRole("note", { name: "Home space" })).not.toBeInTheDocument();
        expect(spaceReads(server)).toHaveLength(0);
      },
    );

    it("keeps the team setup prompt ahead of a Home space suggestion", async () => {
      // With only the Lead on the team and no mandate, the board shows team setup.
      const lead = {
        object: "project.identity",
        id: "orchestrator",
        project_id: PROJECT_ID,
        name: "Lead",
        is_lead: true,
        retired: null,
        router: true,
        reviewer: false,
        instructions: "",
        session_overrides: {},
        agent_id: null,
        active_session_id: null,
        created_by_session_id: null,
        created_at: 1_700_000_000,
        updated_at: null,
      };
      const server = stubServer({
        homeSpaceId: null,
        identities: [lead],
        suggestionId: "overview_1",
      });
      const { client } = renderWithProviders(board());
      expect(await screen.findByRole("button", { name: "Set up my project" })).toBeInTheDocument();
      await settleQueries(client);
      expect(screen.queryByRole("note", { name: "Home space" })).not.toBeInTheDocument();
      expect(screen.queryByRole("note", { name: "Project mandate" })).not.toBeInTheDocument();
      expect(spaceReads(server)).toHaveLength(0);
    });

    it.each([false, true])(
      "reads the suggested Space only once the roster shows setup is done (setup queued: %s)",
      async (setupQueued) => {
        // A queued or sent setup hides the setup prompt, but setup is still underway. The Lead's
        // session read never returns, so the run stays queued.
        if (setupQueued) queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: "" });
        let releaseRoster = () => {};
        const identitiesGate = new Promise<void>((resolve) => {
          releaseRoster = resolve;
        });
        const server = stubServer({
          homeSpaceId: null,
          mandate: "Ship the board.",
          identitiesGate,
          leadSessionGate: new Promise<void>(() => {}),
          suggestionId: "overview_1",
        });
        const { client } = renderWithProviders(board());
        await screen.findByRole("navigation", { name: "Project views" });
        await waitFor(() =>
          expect(server.requests.some((r) => r.path === `${PROJECT}/identities`)).toBe(true),
        );
        await act(async () => {});
        expect(spaceReads(server)).toHaveLength(0);
        releaseRoster();
        if (setupQueued) {
          // The roster and settings settle; only the held Lead session read stays open.
          const rosterKey = factoryIdentitiesOptions(PROJECT_ID).queryKey;
          await waitFor(() => expect(client.getQueryState(rosterKey)?.status).toBe("success"));
          await act(async () => {});
          expect(screen.queryByRole("note", { name: "Home space" })).not.toBeInTheDocument();
          expect(spaceReads(server)).toHaveLength(0);
        } else {
          expect(await screen.findByRole("note", { name: "Home space" })).toBeInTheDocument();
        }
      },
    );
  });

  it("hides the Home tab when no space is linked, and shows Home first once linked while keeping Board default", async () => {
    const unlinked = stubServer({ homeSpaceId: null });
    const { unmount } = renderWithProviders(
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
      { initialEntry: "/projects/Payments?tab=home" },
    );

    const navUnlinked = await screen.findByRole("navigation", { name: "Project views" });
    expect(
      within(navUnlinked)
        .getAllByRole("link")
        .map((el) => el.textContent),
    ).toEqual(["Board", "Config"]);
    expect(within(navUnlinked).getByRole("link", { name: "Board" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(screen.queryByTestId("factory-home-space")).not.toBeInTheDocument();
    expect(unlinked.requests.some((r) => r.path.startsWith("/v1/spaces"))).toBe(false);
    unmount();

    const linked = stubServer({ homeSpaceId: "overview_1" });
    renderWithProviders(
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
    );

    const navLinked = await screen.findByRole("navigation", { name: "Project views" });
    const tabs = within(navLinked).getAllByRole("link");
    expect(tabs.map((el) => el.textContent)).toEqual(["Home", "Board", "Config"]);
    expect(tabs[1]).toHaveAttribute("aria-current", "page");
    // Board load does not fetch the linked space until the owner opens Home.
    expect(linked.requests.some((r) => r.path === "/v1/spaces/overview_1")).toBe(false);

    fireEvent.click(tabs[0]);
    const view = await screen.findByTestId("mock-space-view");
    expect(view).toHaveAttribute("data-space-id", "overview_1");
    expect(within(view).getByText("Space content for Project Overview")).toBeInTheDocument();
    // The Home space is bound to this project, so its tickets are readable to the space.
    expect(view).toHaveAttribute(
      "data-tickets-project",
      JSON.stringify({ id: PROJECT_ID, name: "Payments" }),
    );
    // Ownership reads compare tickets with the viewer's own Factory id.
    expect(view).toHaveAttribute("data-tickets-viewer", JSON.stringify("owner@example.com"));
  });

  it("shows the Home tab on an open page once the Lead links a space, with no reload", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    ownership.real = true;
    try {
      const server = stubServer({ homeSpaceId: null });
      renderWithProviders(
        <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
      );
      const nav = await screen.findByRole("navigation", { name: "Project views" });
      expect(within(nav).queryByRole("link", { name: "Home" })).toBeNull();

      // The Lead links the space from its own session; the page gets no event for it.
      server.homeSpaceId = "overview_1";
      await act(async () => {
        await vi.advanceTimersByTimeAsync(31_000);
      });
      await waitFor(() =>
        expect(
          within(screen.getByRole("navigation", { name: "Project views" })).getByRole("link", {
            name: "Home",
          }),
        ).toBeInTheDocument(),
      );

      // Once linked, the board's clock stops re-reading settings.
      const settingsReads = () =>
        server.requests.filter((r) => r.path === `${PROJECT}/factory` && r.method === "GET").length;
      const linkedReads = settingsReads();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(95_000);
      });
      expect(settingsReads()).toBe(linkedReads);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not re-read settings on the board's clock when Spaces are off, the viewer isn't the owner or the field is omitted", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    ownership.real = true;
    const scenarios = [
      {
        spaces: false,
        owned: true,
        linked: null,
        omit: false,
        tabs: ["Board", "Config"],
      },
      {
        spaces: true,
        owned: false,
        linked: null,
        omit: false,
        tabs: ["Board", "Config"],
      },
      { spaces: true, owned: true, linked: null, omit: true, tabs: ["Board", "Config"] },
    ];
    const check = async (scenario: (typeof scenarios)[number]) => {
      ownership.owned = scenario.owned;
      const server = stubServer({
        homeSpaceId: scenario.linked,
        omitHomeSpaceField: scenario.omit,
      });
      const { unmount } = renderWithProviders(
        <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
        { spaces: scenario.spaces },
      );
      const nav = await screen.findByRole("navigation", { name: "Project views" });
      const settingsReads = () =>
        server.requests.filter((r) => r.path === `${PROJECT}/factory` && r.method === "GET").length;
      const before = settingsReads();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(65_000);
      });
      expect(settingsReads(), JSON.stringify(scenario)).toBe(before);
      expect(
        within(nav)
          .getAllByRole("link")
          .map((el) => el.textContent),
      ).toEqual(scenario.tabs);
      unmount();
    };
    try {
      await check(scenarios[0]);
      await check(scenarios[1]);
      await check(scenarios[2]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("hides the Home tab when spaces is disabled or the viewer is not the owner", async () => {
    stubServer({ homeSpaceId: "overview_1" });
    const { unmount } = renderWithProviders(
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
      { spaces: false },
    );
    const navDisabled = await screen.findByRole("navigation", { name: "Project views" });
    expect(
      within(navDisabled)
        .getAllByRole("link")
        .map((el) => el.textContent),
    ).toEqual(["Board", "Config"]);
    unmount();

    ownership.owned = false;
    stubServer({ homeSpaceId: "overview_1" });
    renderWithProviders(
      <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />,
    );
    const navMember = await screen.findByRole("navigation", { name: "Project views" });
    expect(
      within(navMember)
        .getAllByRole("link")
        .map((el) => el.textContent),
    ).toEqual(["Board", "Config"]);
  });

  it("shows a recovery state when the linked Home space is gone", async () => {
    stubServer({ homeSpaceId: "deleted_1", missingSpaceIds: new Set(["deleted_1"]) });
    const onChangeSpace = vi.fn();
    const onUnlink = vi.fn();
    renderWithProviders(
      <FactoryProjectHomeSpace
        projectId={PROJECT_ID}
        projectName="Payments"
        spaceId="deleted_1"
        active
        onChangeSpace={onChangeSpace}
        onUnlink={onUnlink}
      />,
    );

    expect(await screen.findByText(/This Home space is no longer available/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Choose another space" }));
    expect(onChangeSpace).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Remove Home space" }));
    expect(onUnlink).toHaveBeenCalledTimes(1);
  });

  it("keeps the mounted space and draft on a transient refetch error, and recovers when deleted", async () => {
    const server = stubServer({ homeSpaceId: "overview_1" });
    renderWithProviders(
      <FactoryProjectHomeSpace
        projectId={PROJECT_ID}
        projectName="Payments"
        spaceId="overview_1"
        active
        onChangeSpace={vi.fn()}
        onUnlink={vi.fn()}
      />,
    );

    const draft = await screen.findByLabelText("Space draft");
    fireEvent.change(draft, { target: { value: "unsaved note" } });
    expect(draft).toHaveValue("unsaved note");

    // Transient server failure during refresh keeps the running SpaceView and its draft mounted.
    server.spaceStatusOverride = 500;
    const refreshButton = screen.getByRole("button", { name: "Refresh Home space" });
    fireEvent.click(refreshButton);
    await waitFor(() =>
      expect(
        server.requests.filter((r) => r.path === "/v1/spaces/overview_1").length,
      ).toBeGreaterThan(1),
    );
    await waitFor(() => expect(refreshButton).not.toBeDisabled());
    expect(screen.getByTestId("mock-space-view")).toBeInTheDocument();
    expect(screen.getByLabelText("Space draft")).toHaveValue("unsaved note");

    // Genuine unavailability (404) replaces the mounted SpaceView with the recovery notice.
    server.spaceStatusOverride = 404;
    fireEvent.click(refreshButton);
    expect(await screen.findByText(/This Home space is no longer available/i)).toBeInTheDocument();
  });

  it.each([false, true])("confirms removal from Home (missing space: %s)", async (missing) => {
    const server = stubServer({
      homeSpaceId: "overview_1",
      missingSpaceIds: new Set(missing ? ["overview_1"] : []),
    });
    const { client } = renderWithProviders(
      <>
        <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />
        <Toaster />
      </>,
      { initialEntry: "/projects/Payments?tab=home" },
    );

    const waitForOriginalSpace = async () => {
      if (missing) {
        await screen.findByText(/This Home space is no longer available/i);
      } else {
        await waitFor(() =>
          expect(screen.getByTestId("mock-space-view")).toHaveAttribute(
            "data-space-id",
            "overview_1",
          ),
        );
      }
    };
    const openRemoval = async () => {
      await waitForOriginalSpace();
      if (missing) {
        fireEvent.click(await screen.findByRole("button", { name: "Remove Home space" }));
      } else {
        fireEvent.pointerDown(await screen.findByRole("button", { name: "Home space options" }), {
          button: 0,
        });
        fireEvent.click(await screen.findByRole("menuitem", { name: "Remove Home space" }));
      }
      return within(await screen.findByRole("dialog", { name: "Remove Home space?" }));
    };
    const patchRequests = () => server.requests.filter((request) => request.method === "PATCH");

    let confirmation = await openRemoval();
    expect(confirmation.getByText(/The space itself won’t be deleted/)).toBeInTheDocument();
    expect(patchRequests()).toEqual([]);
    fireEvent.click(confirmation.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(patchRequests()).toEqual([]);

    confirmation = await openRemoval();
    server.homeSpaceId = "ops_2";
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "Remove Home space?" })).not.toBeInTheDocument(),
    );
    expect(patchRequests()).toEqual([]);

    server.homeSpaceId = "overview_1";
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    confirmation = await openRemoval();
    let releaseSave!: () => void;
    server.saveGate = new Promise<void>((resolve) => {
      releaseSave = resolve;
    });
    const removalError = missing ? "Recovery removal failed" : "Removal failed";
    server.nextSaveError = removalError;
    const removeButton = confirmation.getByRole("button", { name: "Remove Home space" });
    fireEvent.click(removeButton);
    await waitFor(() => {
      expect(confirmation.getByRole("button", { name: "Cancel" })).toBeDisabled();
      expect(removeButton).toBeDisabled();
    });
    expect(confirmation.queryByRole("button", { name: "Close" })).not.toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole("dialog", { name: "Remove Home space?" }), {
      key: "Escape",
    });
    expect(screen.getByRole("dialog", { name: "Remove Home space?" })).toBeInTheDocument();
    server.homeSpaceId = "ops_2";
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    await screen.findByText("Space content for Ops Board");
    expect(screen.getByRole("dialog", { name: "Remove Home space?" })).toBeInTheDocument();
    server.homeSpaceId = "overview_1";
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    await waitForOriginalSpace();
    releaseSave();
    expect(
      await screen.findByText(`Couldn’t remove Home space: ${removalError}`),
    ).toBeInTheDocument();
    expect(confirmation.getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(confirmation.getByRole("button", { name: "Remove Home space" })).toBeEnabled();
    expect(patchRequests()).toEqual([
      {
        method: "PATCH",
        path: `${PROJECT}/factory/settings`,
        body: { home_space_id: null, expected_home_space_id: "overview_1" },
      },
    ]);
    server.saveGate = null;
    fireEvent.click(confirmation.getByRole("button", { name: "Remove Home space" }));
    await waitFor(() => {
      expect(patchRequests()).toHaveLength(2);
      expect(patchRequests()[1]).toEqual(patchRequests()[0]);
      const nav = within(screen.getByRole("navigation", { name: "Project views" }));
      expect(nav.queryByRole("link", { name: "Home" })).not.toBeInTheDocument();
      expect(nav.getByRole("link", { name: "Board" })).toHaveAttribute("aria-current", "page");
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("lets the owner pick a non-template space or confirm removal of the Home space in the dialog", async () => {
    const server = stubServer({ homeSpaceId: "overview_1" });
    const onClose = vi.fn();
    const onSaved = vi.fn();
    const { unmount } = renderWithProviders(
      <FactoryHomeSpaceDialog
        projectId={PROJECT_ID}
        projectName="Payments"
        onClose={onClose}
        onSaved={onSaved}
      />,
    );

    const radios = await screen.findAllByRole("radio");
    expect(radios.map((r) => r.textContent)).toEqual(["Ops Board", "Project Overview"]);
    expect(radios[1]).toHaveAttribute("aria-checked", "true");

    let releaseSave!: () => void;
    server.saveGate = new Promise<void>((resolve) => {
      releaseSave = resolve;
    });

    fireEvent.click(radios[0]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    // Dismissing via Escape while the PATCH is pending keeps the dialog open until it settles.
    await waitFor(() => expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled());
    fireEvent.keyDown(screen.getByTestId("factory-home-space-dialog"), { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();

    releaseSave();
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith("ops_2");
    });
    expect(server.requests).toContainEqual({
      method: "PATCH",
      path: `${PROJECT}/factory/settings`,
      body: { home_space_id: "ops_2" },
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    server.saveGate = null;
    unmount();

    onClose.mockClear();
    onSaved.mockClear();
    const { client } = renderWithProviders(
      <FactoryHomeSpaceDialog
        projectId={PROJECT_ID}
        projectName="Payments"
        onClose={onClose}
        onSaved={onSaved}
      />,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Project Overview" }));
    server.nextSaveError = "Link save failed";
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn’t update the Home space: Link save failed",
    );
    const patchRequests = () => server.requests.filter((request) => request.method === "PATCH");
    expect(patchRequests()).toHaveLength(2);
    expect(patchRequests()[1]).toEqual({
      method: "PATCH",
      path: `${PROJECT}/factory/settings`,
      body: { home_space_id: "overview_1" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Remove Home space" }));
    let confirmation = within(await screen.findByRole("dialog", { name: "Remove Home space?" }));
    expect(confirmation.queryByText(/Couldn’t remove Home space/)).not.toBeInTheDocument();
    expect(patchRequests()).toHaveLength(2);
    fireEvent.click(confirmation.getByRole("button", { name: "Cancel" }));
    const picker = within(await screen.findByRole("dialog", { name: "Home space" }));
    expect(picker.getByRole("radiogroup", { name: "Your spaces" })).toBeInTheDocument();
    expect(picker.getAllByRole("radio").map((radio) => radio.textContent)).toEqual([
      "Ops Board",
      "Project Overview",
    ]);
    expect(patchRequests()).toHaveLength(2);

    fireEvent.click(picker.getByRole("button", { name: "Remove Home space" }));
    await screen.findByRole("dialog", { name: "Remove Home space?" });
    server.homeSpaceId = null;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "Remove Home space?" })).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("dialog", { name: "Home space" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Remove Home space" })).not.toBeInTheDocument();
    expect(patchRequests()).toHaveLength(2);

    server.homeSpaceId = "ops_2";
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    fireEvent.click(await screen.findByRole("button", { name: "Remove Home space" }));
    confirmation = within(await screen.findByRole("dialog", { name: "Remove Home space?" }));
    server.nextSaveError = "Removal failed";
    fireEvent.click(confirmation.getByRole("button", { name: "Remove Home space" }));
    expect(await confirmation.findByRole("alert")).toHaveTextContent(
      "Couldn’t remove Home space: Removal failed",
    );
    expect(patchRequests()).toHaveLength(3);
    expect(patchRequests()[2]).toEqual({
      method: "PATCH",
      path: `${PROJECT}/factory/settings`,
      body: { home_space_id: null, expected_home_space_id: "ops_2" },
    });
    server.saveGate = new Promise<void>((resolve) => {
      releaseSave = resolve;
    });
    const removeButton = confirmation.getByRole("button", { name: "Remove Home space" });
    fireEvent.click(removeButton);
    await waitFor(() => {
      expect(patchRequests()).toHaveLength(4);
      expect(confirmation.getByRole("button", { name: "Cancel" })).toBeDisabled();
      expect(removeButton).toBeDisabled();
    });
    expect(confirmation.queryByRole("button", { name: "Close" })).not.toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole("dialog", { name: "Remove Home space?" }), {
      key: "Escape",
    });
    expect(screen.getByRole("dialog", { name: "Remove Home space?" })).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Home space" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
    expect(screen.queryByRole("radiogroup", { name: "Your spaces" })).not.toBeInTheDocument();
    await act(async () => {
      fireEvent.click(removeButton);
    });
    expect(patchRequests()).toHaveLength(4);
    expect(patchRequests()[3]).toEqual({
      method: "PATCH",
      path: `${PROJECT}/factory/settings`,
      body: { home_space_id: null, expected_home_space_id: "ops_2" },
    });
    releaseSave();
    await waitFor(() => {
      expect(onSaved).toHaveBeenCalledWith(null);
    });
    expect(server.requests).toContainEqual({
      method: "PATCH",
      path: `${PROJECT}/factory/settings`,
      body: { home_space_id: null, expected_home_space_id: "ops_2" },
    });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("retries an older server's expected-id refusal once and unlinks Home", async () => {
    const server = stubServer({ homeSpaceId: "overview_1", refusesExpectedHomeSpace: true });
    renderWithProviders(
      <FactoryHomeSpaceDialog projectId={PROJECT_ID} projectName="Payments" onClose={vi.fn()} />,
    );
    fireEvent.click(await screen.findByRole("radio", { name: "Project Overview" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove Home space" }));
    const confirmation = within(await screen.findByRole("dialog", { name: "Remove Home space?" }));
    fireEvent.click(confirmation.getByRole("button", { name: "Remove Home space" }));
    await waitFor(() => {
      expect(server.homeSpaceId).toBeNull();
      expect(server.requests.filter((request) => request.method === "PATCH")).toEqual([
        {
          method: "PATCH",
          path: `${PROJECT}/factory/settings`,
          body: { home_space_id: null, expected_home_space_id: "overview_1" },
        },
        {
          method: "PATCH",
          path: `${PROJECT}/factory/settings`,
          body: { home_space_id: null },
        },
      ]);
      expect(screen.queryByRole("dialog", { name: "Remove Home space?" })).not.toBeInTheDocument();
    });
  });

  it.each([
    { status: 422, detail: [{ type: "extra_forbidden", loc: ["body", "another_field"] }] },
    { status: 422, detail: [{ type: "value_error", loc: ["body", "expected_home_space_id"] }] },
    { status: 409, detail: [{ type: "extra_forbidden", loc: ["body", "expected_home_space_id"] }] },
    { status: 422, detail: null },
  ])("does not retry an unrelated refusal: $status $detail", async ({ status, detail }) => {
    const fetch = vi.fn(async () => Response.json({ detail }, { status }));
    vi.stubGlobal("fetch", fetch);
    await expect(setHomeSpace(PROJECT_ID, null, "overview_1")).rejects.toMatchObject({ status });
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("does not retry again when an older server also refuses the fallback", async () => {
    const fetch = vi.fn(async () =>
      Response.json(
        { detail: [{ type: "extra_forbidden", loc: ["body", "expected_home_space_id"] }] },
        { status: 422 },
      ),
    );
    vi.stubGlobal("fetch", fetch);
    await expect(setHomeSpace(PROJECT_ID, null, "overview_1")).rejects.toMatchObject({
      status: 422,
    });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it.each(["home", "missing", "picker"])(
    "refreshes the current Home and shows a removal conflict from %s",
    async (entryPoint) => {
      const server = stubServer({
        homeSpaceId: "overview_1",
        missingSpaceIds: new Set(entryPoint === "missing" ? ["overview_1"] : []),
      });
      renderWithProviders(
        <>
          {entryPoint === "picker" ? (
            <FactoryHomeSpaceDialog
              projectId={PROJECT_ID}
              projectName="Payments"
              onClose={vi.fn()}
            />
          ) : (
            <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />
          )}
          <Toaster />
        </>,
        { initialEntry: "/projects/Payments?tab=home" },
      );
      if (entryPoint === "home") {
        await screen.findByText("Space content for Project Overview");
        fireEvent.pointerDown(screen.getByRole("button", { name: "Home space options" }), {
          button: 0,
        });
        fireEvent.click(await screen.findByRole("menuitem", { name: "Remove Home space" }));
      } else {
        if (entryPoint === "picker") {
          fireEvent.click(await screen.findByRole("radio", { name: "Project Overview" }));
        }
        fireEvent.click(await screen.findByRole("button", { name: "Remove Home space" }));
      }
      const confirmation = within(
        await screen.findByRole("dialog", { name: "Remove Home space?" }),
      );
      const settingsReads = () =>
        server.requests.filter(
          (request) => request.method === "GET" && request.path === `${PROJECT}/factory`,
        ).length;
      const readsBefore = settingsReads();
      // Another tab links a different Home after this tab has opened confirmation.
      server.homeSpaceId = "ops_2";
      fireEvent.click(confirmation.getByRole("button", { name: "Remove Home space" }));

      if (entryPoint === "picker") {
        const picker = within(await screen.findByRole("dialog", { name: "Home space" }));
        expect(picker.getByRole("alert")).toHaveTextContent("The Home space changed.");
      } else {
        expect(await screen.findAllByText(/The Home space changed./)).not.toHaveLength(0);
      }
      expect(server.requests.filter((request) => request.method === "PATCH")).toEqual([
        {
          method: "PATCH",
          path: `${PROJECT}/factory/settings`,
          body: { home_space_id: null, expected_home_space_id: "overview_1" },
        },
      ]);
      await waitFor(() => {
        expect(settingsReads()).toBeGreaterThan(readsBefore);
        expect(
          screen.queryByRole("dialog", { name: "Remove Home space?" }),
        ).not.toBeInTheDocument();
      });
      expect(server.homeSpaceId).toBe("ops_2");
      if (entryPoint === "picker") {
        expect(screen.getByRole("radio", { name: "Ops Board" })).toHaveAttribute(
          "aria-checked",
          "true",
        );
      } else {
        expect(await screen.findByText("Space content for Ops Board")).toBeInTheDocument();
      }
    },
  );

  it("exposes Home space in the owner project menu only when spaces and server support are enabled", async () => {
    stubServer({ homeSpaceId: null });
    const supported = renderWithProviders(<ProjectHomeTitle projectName="Payments" />);
    fireEvent.pointerDown(
      await screen.findByRole("button", { name: "Project actions for Payments" }),
      { button: 0 },
    );
    expect(await screen.findByTestId("project-home-space")).toBeInTheDocument();
    supported.unmount();

    // Older server omitting `home_space_id` hides the menu item so the owner cannot trigger a 422.
    stubServer({ homeSpaceId: null, omitHomeSpaceField: true });
    const olderServer = renderWithProviders(<ProjectHomeTitle projectName="Payments" />);
    fireEvent.pointerDown(
      await screen.findByRole("button", { name: "Project actions for Payments" }),
      { button: 0 },
    );
    await screen.findByTestId("project-edit-mandate");
    expect(screen.queryByTestId("project-home-space")).not.toBeInTheDocument();
    olderServer.unmount();

    // Spaces feature off hides the menu item.
    stubServer({ homeSpaceId: null });
    const spacesOff = renderWithProviders(<ProjectHomeTitle projectName="Payments" />, {
      spaces: false,
    });
    fireEvent.pointerDown(
      await screen.findByRole("button", { name: "Project actions for Payments" }),
      { button: 0 },
    );
    await screen.findByTestId("project-edit-mandate");
    expect(screen.queryByTestId("project-home-space")).not.toBeInTheDocument();
    spacesOff.unmount();

    // Non-owner Manager does not see the owner-only menu item.
    ownership.owned = false;
    stubServer({ homeSpaceId: "overview_1" });
    renderWithProviders(<ProjectHomeTitle projectName="Payments" />);
    fireEvent.pointerDown(
      await screen.findByRole("button", { name: "Project actions for Payments" }),
      { button: 0 },
    );
    await screen.findByTestId("project-edit-mandate");
    expect(screen.queryByTestId("project-home-space")).not.toBeInTheDocument();
  });

  it("clears tab=home when searching tickets and preserves unrelated URL parameters", async () => {
    stubServer({ homeSpaceId: "overview_1" });
    function LocationProbe() {
      const location = useLocation();
      return <div data-testid="location-search">{location.search}</div>;
    }
    renderWithProviders(
      <>
        <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={<div />} />
        <LocationProbe />
      </>,
      { initialEntry: "/projects/Payments?tab=home&tool=team" },
    );

    expect(await screen.findByTestId("mock-space-view")).toBeInTheDocument();
    const search = screen.getByRole("searchbox", { name: "Search tickets" });
    fireEvent.change(search, { target: { value: "invoice" } });

    await waitFor(() => {
      const params = new URLSearchParams(screen.getByTestId("location-search").textContent ?? "");
      expect(params.get("tab")).toBeNull();
      expect(params.get("tool")).toBe("team");
    });
  });

  it("does not override navigation if the user leaves the project while saving a Home space", async () => {
    const server = stubServer({ homeSpaceId: null });
    let releaseSave!: () => void;
    server.saveGate = new Promise<void>((resolve) => {
      releaseSave = resolve;
    });
    let leaveProject!: () => void;
    function LeaveHarness() {
      const navigate = useNavigate();
      leaveProject = () => void navigate("/space");
      return null;
    }
    function PathProbe() {
      const location = useLocation();
      return <div data-testid="current-path">{location.pathname + location.search}</div>;
    }
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, retryDelay: 0 }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={serverInfo({ spaces: true })}>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/projects/Payments"]}>
              <PathProbe />
              <LeaveHarness />
              <Routes>
                <Route
                  path="/projects/:projectName"
                  element={<ProjectHomeTitle projectName="Payments" />}
                />
                <Route path="/space" element={<div data-testid="space-list">Spaces</div>} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );

    fireEvent.pointerDown(
      await screen.findByRole("button", { name: "Project actions for Payments" }),
      { button: 0 },
    );
    fireEvent.click(await screen.findByTestId("project-home-space"));
    const radios = await screen.findAllByRole("radio");
    fireEvent.click(radios[0]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled());

    // User leaves the project (e.g., browser Back) before the settings PATCH completes.
    act(() => leaveProject());
    expect(await screen.findByTestId("space-list")).toBeInTheDocument();
    expect(screen.getByTestId("current-path")).toHaveTextContent("/space");

    releaseSave();
    await waitFor(() =>
      expect(server.requests).toContainEqual({
        method: "PATCH",
        path: `${PROJECT}/factory/settings`,
        body: { home_space_id: "ops_2" },
      }),
    );
    // Settling the stale save must not redirect back to the project.
    expect(screen.getByTestId("current-path")).toHaveTextContent("/space");
  });
});
