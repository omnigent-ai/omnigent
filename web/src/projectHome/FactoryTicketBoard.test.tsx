// Ticket board journeys guard permissions, mandate notices, setup, live updates and panel navigation.
import {
  Profiler,
  useState,
  type ComponentProps,
  type ProfilerOnRenderCallback,
  type ReactNode,
} from "react";
import { toast } from "sonner";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { fetchConversationById } from "@/hooks/useOpenSessionRow";
import { sessionRowsPage } from "@/lib/sidebarData";
import { wireListRow } from "@/test/sessionListWire";
import { installResizableWidth } from "@/test/resizableWidth";
import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import {
  InitialNavigationProvider,
  reactRouterRouting,
  RoutingProvider,
  type RoutingApi,
} from "@/lib/routing";
import type * as IdentityModule from "@/lib/identity";
import type * as DndCoreModule from "@dnd-kit/core";
import type * as NewChatDialogModule from "@/shell/NewChatDialog";
import * as imageSource from "@/lib/imageSource";
import { ticketMediaMarkdown } from "./factoryTicketMediaFormat";
import { stripBasePath } from "@/lib/basePath";
import {
  registerRateLimitRecovery,
  resetRateLimitWindowForTests,
  rateLimitRemainingMs,
} from "@/lib/throttleWindow";
import { observeServerResponse } from "@/lib/serverRestart";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import { RateLimitBanner } from "@/components/RateLimitBanner";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { userColor } from "@/lib/userBadge";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, resolveServerInfo, type ServerInfo } from "@/lib/capabilities";
import type * as MobileViewportModule from "@/hooks/useIsMobileViewport";
import type * as SessionPanelModule from "./ProjectSessionPanel";
import {
  factoryKeys,
  factorySharesKey,
  type ApprovalRule,
  type FactorySettings,
  type FactorySpend,
  type FactoryWorkRules,
  type TicketGroupLane,
} from "@/lib/factoryApi";
import { useProjectFolderMenu } from "@/shell/Sidebar";
import { factoryUpdatesSocket, type SessionUpdatesFrame } from "@/lib/sessionUpdatesSocket";
import { watchTicketActivity } from "@/lib/ticketActivityUpdates";
import { saveScrollTop } from "@/shell/useScrollRestore";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import {
  cardActivity,
  CardStatusProvider,
  TicketCardStatusLine,
  useCardStatus,
} from "./FactoryTicketCardStatus";
import { TicketLabelChips } from "./FactoryTicketLabelControls";
import { approvedText } from "./factoryTicketLabels";
import { FactoryTicketFinalResult } from "./FactoryTicketFinalResult";
import { ProjectHomePage } from "@/pages/ProjectHomePage";
import { FactoryTicketBoard } from "./FactoryTicketBoard";
import {
  readSavedTicketFilters,
  ticketFilterStorageKey,
  writeSavedTicketFilters,
} from "./factoryTicketFilters";
import { useProjectToolsColumnStore } from "./FactoryProjectToolsRail";
import { resetSharedWidthStoreForTesting } from "@/hooks/useResizablePanel";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { readPanelSizePreference } from "@/lib/panelSizePreferences";
import {
  projectLeadLandingPath,
  projectTicketChatSearch,
  teamEditorReturnState,
  withPreviousPanelSession,
} from "./projectHomeNavigation";
import { useStartFactoryLead } from "./useFactoryLead";
import { FactorySessionIdentity } from "./FactorySessionIdentity";
import {
  queueProjectSetup,
  resetSetupRunsForTesting,
  SETUP_SEND_WAIT_MS,
} from "./FactorySetupProject";
import { conversationRegistry } from "@/store/conversationRegistry";
import { initChatStore, useChatStore, type ChatState } from "@/store/chatStore";
import { SIGNED_OUT_DRAFT_OWNER } from "@/lib/workspaceDraftOwner";
import { dropFactoryDrafts } from "./factoryTicketDrafts";
import {
  ProjectHomeHeaderActions,
  ProjectHomeTitle,
  useProjectBoardSearchStore,
  useProjectComposerStore,
} from "./ProjectHomeHeader";

const viewport = vi.hoisted(() => ({ phone: false, real: false }));
const sessionPanel = vi.hoisted(() => ({ real: false }));
const identity = vi.hoisted(() => ({
  known: true,
  owner: null as string | null,
  listeners: new Set<() => void>(),
}));
const boardProfiler = vi.hoisted(() => ({
  onRender: undefined as ProfilerOnRenderCallback | undefined,
}));
// The real lane subtree excludes the toolbar's raw search input subscription.
vi.mock("@dnd-kit/core", async (importOriginal) => {
  const actual = await importOriginal<typeof DndCoreModule>();
  return {
    ...actual,
    DndContext: (props: ComponentProps<typeof actual.DndContext>) =>
      boardProfiler.onRender ? (
        <Profiler id="board" onRender={boardProfiler.onRender}>
          <actual.DndContext {...props} />
        </Profiler>
      ) : (
        <actual.DndContext {...props} />
      ),
  };
});
vi.mock("@/hooks/useIsMobileViewport", async (importOriginal) => {
  const actual = await importOriginal<typeof MobileViewportModule>();
  return {
    ...actual,
    useIsMobileViewport: () => {
      const phone = actual.useIsMobileViewport();
      return viewport.real ? phone : viewport.phone;
    },
  };
});
vi.mock("@/shell/Sidebar", () => ({ useProjectFolderMenu: vi.fn() }));
vi.mock("@/shell/NewChatDialog", async (importOriginal) => ({
  ...(await importOriginal<typeof NewChatDialogModule>()),
  NewChatLandingScreen: ({ onClose }: { onClose: () => void }) => (
    <button type="button" onClick={onClose}>
      Close new session composer
    </button>
  ),
}));
vi.mock("@/projectHome/ProjectKanbanBoard", () => ({
  ProjectKanbanBoard: () => <p data-testid="sessions-board">Sessions</p>,
}));
vi.mock("@/components/chat/FullSessionChat", () => ({
  FullSessionChat: () => <textarea aria-label="Message" />,
}));
vi.mock("@/projectHome/ProjectSessionPanel", async (importOriginal) => {
  const { ProjectSessionPanel } = await importOriginal<typeof SessionPanelModule>();
  return {
    ProjectSessionPanel: ({
      sessionId,
      panelTitle,
      notice,
      emptyStatus,
      back,
      onClose,
    }: {
      sessionId: string;
      panelTitle?: string;
      notice?: ReactNode;
      emptyStatus?: string;
      back?: { label: string; onBack: () => void };
      onClose: () => void;
    }) =>
      sessionPanel.real ? (
        <ProjectSessionPanel
          sessionId={sessionId}
          panelTitle={panelTitle}
          notice={notice}
          emptyStatus={emptyStatus}
          back={back}
          onClose={onClose}
        />
      ) : (
        <section data-testid="project-session-panel">
          {back && (
            <button type="button" onClick={back.onBack}>
              {back.label}
            </button>
          )}
          {panelTitle ?? `Chat with ${sessionId}`}
          {notice && <div data-testid="project-session-panel-notice">{notice}</div>}
          {emptyStatus && <p role="status">{emptyStatus}</p>}
          <textarea aria-label="Message" />
          <Link to={`/c/${sessionId}`} aria-label="Open full session">
            Expand
          </Link>
          <button type="button" onClick={onClose}>
            Close panel
          </button>
        </section>
      ),
  };
});

vi.mock("@/lib/ticketActivityUpdates", () => ({ watchTicketActivity: vi.fn() }));
// Drafts are kept once the server has said who's signed in.
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getIdentityStatus: () =>
    identity.known ? { kind: "signedIn", userId: identity.owner } : { kind: "unknown" },
  getCurrentUserId: () => identity.owner,
  subscribeIdentity: (listener: () => void) => {
    identity.listeners.add(listener);
    return () => {
      identity.listeners.delete(listener);
    };
  },
}));

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const TICKET_ID = "fedcba9876543210fedcba9876543210";
const NEW_TICKET_ID = "aaaaaaaaaaaaaaaabbbbbbbbbbbbbbbb";
// Every Factory route a project home could call; none may be called while it's off.
const FACTORY_ROUTE = /\/factory\b|\/tickets\b|\/read-state\b|\/telemetry\b|\/files\b|\/kpis\b/;

interface Recorded {
  method: string;
  path: string;
  body: unknown;
}

type Reply = [status: number, body: unknown, headers?: Record<string, string>];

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
 * *level*. `override` answers a request first, and `extraSettings` adds to each settings read.
 */
function serve({
  owned,
  optedIn = true,
  level,
  mandate = "Ship the board.",
  extraSettings,
  betaAvailable,
  override,
}: {
  owned: boolean;
  optedIn?: boolean;
  level: number;
  mandate?: string;
  extraSettings?: () => Record<string, unknown>;
  betaAvailable?: boolean;
  override?: (
    method: string,
    path: string,
    body: unknown,
    url: URL,
    headers: Headers,
  ) => Reply | undefined | Promise<Reply | undefined>;
}): Recorded[] {
  const recorded: Recorded[] = [];
  const settings = {
    project_id: PROJECT_ID,
    enabled: true,
    beta_available: betaAvailable,
    mandate,
    stages: {
      stages: [
        { id: "open", name: "Open", is_complete: false },
        { id: "done", name: "Done", is_complete: true },
      ],
      initial_stage_id: "open",
    },
    permission_level: level,
    max_concurrent_helpers: 10,
  };
  const list = (data: unknown[]) => ({ object: "list", data, next_cursor: null });
  async function answer(
    method: string,
    url: URL,
    body: unknown,
    headers?: HeadersInit,
  ): Promise<Reply> {
    const path = url.pathname;
    const fromOverride = await override?.(method, path, body, url, new Headers(headers));
    if (fromOverride) return fromOverride;
    if (path === "/v1/me") return [200, { user_id: "owner@example.com" }];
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
    if (path === `${project}/factory`) {
      return optedIn ? [200, { ...settings, ...extraSettings?.() }] : [404, {}];
    }
    if (path === `${project}/identities`) {
      return [200, { ...list([]), router_identity_id: null }];
    }
    if (path === `${project}/files` || path === `${project}/files/folders`) return [200, list([])];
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
      if (rest === "/sign-offs" && method === "GET")
        return [
          200,
          {
            snapshot: "a".repeat(64),
            last_position: ticket().last_position,
            pending: [],
            approvals: [],
            stored_commits: [],
          },
        ];
      if (rest === "/events") return [200, list(id === TICKET_ID ? events : [])];
      if (rest === "/sessions") return [200, list([])];
      if (rest === "/attachments") return [200, list([])];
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
      url.pathname = stripBasePath(url.pathname);
      const method = init?.method ?? "GET";
      const body =
        typeof init?.body === "string"
          ? (JSON.parse(init.body) as unknown)
          : init?.body instanceof FormData
            ? init.body
            : undefined;
      recorded.push({ method, path: `${url.pathname}${url.search}`, body });
      const [status, reply, headers] = await answer(method, url, body, init?.headers);
      if (reply instanceof Response) return reply;
      return new Response(JSON.stringify(reply), {
        status,
        headers: { "Content-Type": "application/json", ...headers },
      });
    }),
  );
  return recorded;
}

/** Answers the project's roles with its Lead, whose session is lead-1. */
function serveLead(_method: string, path: string): Reply | undefined {
  if (path !== `/v1/projects/${PROJECT_ID}/identities`) return undefined;
  const lead = {
    id: "orchestrator",
    name: "Lead",
    is_lead: true,
    instructions: "",
    session_overrides: {},
    active_session_id: "lead-1",
    created_by_session_id: null,
    router: true,
    retired: null,
  };
  return [200, { object: "list", data: [lead], next_cursor: null, router_identity_id: null }];
}

function LocationProbe({ sideChat = false }: { sideChat?: boolean }) {
  const location = useLocation();
  const navigate = useNavigate();
  const search = new URLSearchParams(location.search);
  const ticketId = search.get("ticket");
  return (
    <>
      <output data-testid="location">{`${location.pathname}${location.search}`}</output>
      <Link to="/elsewhere">Leave project</Link>
      <Link to="/projects/Payments">Back to project</Link>
      <Link to="/projects/Ledger">Open Ledger</Link>
      <Link to="/projects/Payments?needs=input&owner=sam%40example.test">Open filtered link</Link>
      <Link to="/projects/Payments?owner=sam%40example.test">Open owner link</Link>
      <Link to="/projects/Payments?needs=input&owner=sam%40example.test&owner=sam%40example.org">
        Open two-owner link
      </Link>
      {sideChat && ticketId && (
        <Link to={projectTicketChatSearch(ticketId, "lead-1", search)}>Open ticket side chat</Link>
      )}
      <span data-testid="history-controls">
        <button type="button" onClick={() => navigate(-1)}>
          Back once
        </button>
        <button type="button" onClick={() => navigate(1)}>
          Forward once
        </button>
      </span>
    </>
  );
}

/** The project menu calls the folder menu's actions as it opens and closes. */
function mockProjectFolderMenu() {
  vi.mocked(useProjectFolderMenu).mockReturnValue({
    actions: {
      openRename: () => undefined,
      openSettings: () => undefined,
      openDelete: () => undefined,
      onMenuOpen: () => undefined,
      onMenuClose: () => undefined,
      onCloseAutoFocus: () => undefined,
    },
    dialogs: null,
  } as unknown as ReturnType<typeof useProjectFolderMenu>);
}

/** Opens the project's ⋯ menu, which `renderHome` mounts with `title`. */
function openProjectMenu() {
  fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
    button: 0,
  });
}

const constantKeyRouting = {
  ...reactRouterRouting,
  useLocation: () => ({ ...useLocation(), key: "default", state: null }),
};

function renderHome(
  factory: boolean,
  entry = "/projects/Payments",
  options: {
    client?: QueryClient;
    factoryAvailable?: boolean;
    push?: boolean;
    sidebar?: boolean;
    /** Also mounts the header title, which holds the desktop project menu. */
    title?: boolean;
    /** Server capabilities that replace the fallback's for this render. */
    serverInfo?: Partial<ServerInfo>;
    basename?: string;
    sideChat?: boolean;
    fullSession?: ReactNode;
    reactStrictMode?: boolean;
    routing?: RoutingApi;
    /** History to start from, ending at the shown entry; replaces *entry*. */
    entries?: (string | { pathname: string; search?: string; state?: unknown })[];
    /** Also mounts the page's rate-limit banner, which re-reads what a window held back. */
    banner?: boolean;
  } = {},
) {
  const client =
    options.client ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  if (options.title === true) mockProjectFolderMenu();
  const page = (
    <>
      {options.title === true && <ProjectHomeTitle projectName="Payments" />}
      <ProjectHomeHeaderActions projectName="Payments" />
      <ProjectHomePage />
    </>
  );
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          features: { factory },
          ticket_activity_push: options.push === true,
          factory_available: "factoryAvailable" in options ? options.factoryAvailable : factory,
          ...options.serverInfo,
        }}
      >
        <TooltipProvider>
          <RoutingProvider value={options.routing ?? reactRouterRouting}>
            <MemoryRouter basename={options.basename} initialEntries={options.entries ?? [entry]}>
              <InitialNavigationProvider>
                <Routes>
                  <Route
                    path="/projects/:projectName"
                    element={
                      options.sidebar ? (
                        <SidebarDataProvider identityReady={false}>{page}</SidebarDataProvider>
                      ) : (
                        page
                      )
                    }
                  />
                  <Route path="/elsewhere" element={<p>Elsewhere</p>} />
                  <Route
                    path="/c/:sessionId"
                    element={options.fullSession ?? <p>Full session page</p>}
                  />
                </Routes>
                <LocationProbe sideChat={options.sideChat} />
                {options.banner === true && <RateLimitBanner />}
              </InitialNavigationProvider>
            </MemoryRouter>
          </RoutingProvider>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
    { reactStrictMode: options.reactStrictMode },
  );
  return client;
}

function factoryRequests(recorded: Recorded[]): string[] {
  return recorded.map((request) => request.path).filter((path) => FACTORY_ROUTE.test(path));
}

/**
 * Leaves an unsent new ticket for this project and puts a draft in this window for another one,
 * returning the drafts kept for a project.
 */
async function seedNewTicketDrafts() {
  fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
  fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
    target: { value: "Add an audit log" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  const other = JSON.stringify(["(signed out)", "other-project", "new", "title"]);
  sessionStorage.setItem(
    `omnigent:review-drafts:v1:factory-tickets:${encodeURIComponent(other)}`,
    JSON.stringify({ v: 1, key: other, value: "Elsewhere" }),
  );
  const draftsFor = (projectId: string) =>
    Object.keys(sessionStorage).filter(
      (key) => key.includes("factory-tickets") && key.includes(projectId),
    );
  expect(draftsFor(PROJECT_ID)).toHaveLength(1);
  expect(draftsFor("other-project")).toHaveLength(1);
  return draftsFor;
}

async function openTicketCard() {
  const lane = await screen.findByRole("region", { name: "Open" });
  const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
  fireEvent.click(card);
  return screen.findByTestId("factory-ticket-panel");
}

function captureSessionFrames() {
  const listeners = new Set<(frame: SessionUpdatesFrame) => void>();
  vi.spyOn(factoryUpdatesSocket, "subscribe").mockImplementation((listener) => {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  });
  return (frame: SessionUpdatesFrame) => {
    for (const listener of listeners) listener(frame);
  };
}

function observeLanePages() {
  const observers = new Map<object, { root: Element | Document | null; intersect: () => void }>();
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      constructor(callback: IntersectionObserverCallback, options: IntersectionObserverInit) {
        observers.set(this, {
          root: options.root ?? null,
          intersect: () =>
            callback(
              [{ isIntersecting: true } as IntersectionObserverEntry],
              this as unknown as IntersectionObserver,
            ),
        });
      }
      observe() {}
      disconnect() {
        observers.delete(this);
      }
    },
  );
  return async (root: HTMLElement, scroll = true) => {
    if (scroll) {
      await act(async () => {
        fireEvent.wheel(root, { deltaY: 100 });
        fireEvent.scroll(root, { target: { scrollTop: root.scrollTop + 100 } });
      });
    }
    await act(async () => {
      for (const observer of [...observers.values()]) {
        if (observer.root === root) observer.intersect();
      }
    });
  };
}

function observeLaneResizes() {
  const observers = new Map<
    object,
    { root?: Element; resize: (width: number, height: number) => void }
  >();
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback: ResizeObserverCallback) {
        observers.set(this, {
          resize: (width, height) =>
            callback(
              [
                {
                  target: observers.get(this)!.root,
                  contentRect: { width, height },
                } as ResizeObserverEntry,
              ],
              this as unknown as ResizeObserver,
            ),
        });
      }
      observe(root: Element) {
        observers.get(this)!.root = root;
      }
      disconnect() {
        observers.delete(this);
      }
    },
  );
  return async (root: HTMLElement, width = 320, height = root.clientHeight) => {
    await act(async () => {
      for (const observer of [...observers.values()]) {
        if (observer.root === root) observer.resize(width, height);
      }
    });
  };
}

beforeEach(async () => {
  vi.stubGlobal(
    "fetch",
    async () => new Response(JSON.stringify({ features: { reduced_ui_polling: true } })),
  );
  const info = await resolveServerInfo();
  info.features = { ...info.features, reduced_ui_polling: true };
  identity.known = true;
  identity.owner = null;
  for (const listener of identity.listeners) listener();
  viewport.phone = false;
  viewport.real = false;
  sessionPanel.real = false;
  vi.mocked(watchTicketActivity)
    .mockReset()
    .mockReturnValue(() => {});
});

afterEach(() => {
  cleanup();
  boardProfiler.onRender = undefined;
  viewport.phone = false;
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  // A test's 429 must not hold the next test's requests back.
  resetRateLimitWindowForTests();
  useProjectBoardSearchStore.setState({ query: "" });
  // Ticket drafts outlive a render, so each test starts without another's.
  sessionStorage.clear();
  localStorage.clear();
  resetSharedWidthStoreForTesting();
});

function advanceTicketSearch() {
  // Let the board's search debounce elapse before waiting for results.
  act(() => {
    vi.advanceTimersByTime(250);
  });
}

describe("Expanded Factory ticket", () => {
  // Its first import would count against the wait for the first opened file.
  beforeAll(() => import("@/shell/FileViewer"));
  const layouts = [
    { phone: false, basename: "/" },
    { phone: true, basename: "/" },
    { phone: false, basename: "/preview" },
    { phone: true, basename: "/preview" },
  ];
  it.each(
    layouts.flatMap((layout) =>
      [
        { roles: "Lead and Engineer", indices: [0, 1] },
        { roles: "Reviewer and Worker", indices: [2, 3] },
        { roles: "Previous worker", indices: [4] },
      ].map((group) => ({ ...layout, ...group })),
    ),
  )(
    "opens $roles in full sessions and returns Back (phone=$phone, base=$basename)",
    async ({ phone, basename, indices }) => {
      viewport.phone = phone;
      const sessionIds = ["lead-1", "engineer-1", "reviewer-1", "worker-1", "archived-1"];
      const names = ["Lead", "Engineer", "Reviewer", "Worker", "Previous worker"];
      serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (method, path) => {
          if (path.endsWith("/identities")) {
            const lead = (serveLead(method, path)![1] as { data: object[] }).data[0];
            return [
              200,
              {
                data: sessionIds.slice(0, 3).map((sessionId, index) => ({
                  ...lead,
                  id: index === 0 ? "orchestrator" : names[index].toLowerCase(),
                  name: names[index],
                  is_lead: index === 0,
                  active_session_id: sessionId,
                })),
                next_cursor: null,
              },
            ];
          }
          if (path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}/sessions`)
            return [
              200,
              {
                data: sessionIds.map((sessionId) => ({
                  session_id: sessionId,
                  involvement: "Worked on this ticket",
                })),
                next_cursor: null,
              },
            ];
          if (path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`)
            return [
              200,
              ticket({
                ask: {
                  reason: "question",
                  question: "Continue?",
                  raised_by_session_id: "engineer-1",
                },
              }),
            ];
          const sessionIndex = sessionIds.findIndex(
            (sessionId) => path === `/v1/sessions/${sessionId}`,
          );
          if (sessionIndex >= 0)
            return [
              200,
              {
                id: sessionIds[sessionIndex],
                title: names[sessionIndex],
                status: "idle",
                archived: sessionIndex === 4,
                created_at: 1_700_000_000,
              },
            ];
          return undefined;
        },
      });
      const prefix = basename === "/" ? "" : basename;
      const origin = `/projects/Payments?ticket=${TICKET_ID}`;
      renderHome(true, `${prefix}${origin}`, { basename, title: true });
      const initialPanel = await screen.findByTestId("factory-ticket-panel");
      fireEvent.change(await within(initialPanel).findByRole("textbox", { name: "Comment" }), {
        target: { value: "Keep this ticket comment while opening chats" },
      });
      const openSessionAndReturn = async (index: number) => {
        const sessionId = sessionIds[index];
        const panel = await screen.findByTestId("factory-ticket-panel");
        const roles = await within(panel).findByRole("region", { name: "Roles and sessions" });
        const card = await within(roles).findByRole("link", {
          name: new RegExp(`^${names[index]}`),
        });
        await waitFor(() =>
          expect(within(roles).getAllByRole("link")).toHaveLength(sessionIds.length),
        );
        expect(card).toHaveAttribute("href", `${prefix}/c/${sessionId}`);
        if (index === 4)
          expect(within(card).getByTestId("factory-role-status")).toHaveTextContent(/^Archived$/);
        expect(fireEvent.click(card, { ctrlKey: true })).toBe(true);
        expect(screen.getByTestId("location").textContent).toBe(origin);
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        fireEvent.click(card);
        expect(await screen.findByText("Full session page")).toBeVisible();
        expect(screen.getByTestId("location").textContent).toBe(`/c/${sessionId}`);
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        fireEvent.click(screen.getByRole("button", { name: "Back once" }));
        const returnedPanel = await screen.findByTestId("factory-ticket-panel");
        expect(await within(returnedPanel).findByRole("textbox", { name: "Comment" })).toHaveValue(
          "Keep this ticket comment while opening chats",
        );
        expect(screen.getByTestId("location").textContent).toBe(origin);
      };
      await indices.reduce(
        (previous, index) => previous.then(() => openSessionAndReturn(index)),
        Promise.resolve(),
      );
    },
  );

  it("closes with Escape on a phone after expanding on desktop", async () => {
    serve({ owned: true, level: LEVEL_READ });
    const client = renderHome(true);
    const panel = await openTicketCard();
    fireEvent.click(await within(panel).findByRole("button", { name: "Expand ticket" }));
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {},
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    await act(async () => {
      viewport.phone = true;
      client.setQueryData<FactorySettings>(
        factoryKeys.settings(PROJECT_ID),
        (settings) => settings && { ...settings, mandate: "phone escape" },
      );
    });
    await waitFor(() =>
      expect(screen.getByRole("complementary", { name: "Ticket" })).toHaveClass("w-full"),
    );
    fireEvent.keyDown(panel, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
    expect(screen.getByTestId("factory-ticket-board")).toBeVisible();
  });

  it("defers a covered ticket's saved scroll until its side chat closes", async () => {
    serve({ owned: true, level: LEVEL_READ });
    saveScrollTop(JSON.stringify(["factory-ticket", PROJECT_ID, TICKET_ID]), 180);
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&chat=lead-1`);
    const panel = await screen.findByTestId("factory-ticket-panel");
    await within(panel).findByText("It loops after sign-in.");
    expect(screen.getByTestId("factory-ticket-main").scrollTop).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
    await within(panel).findByRole("button", { name: "Copy link to ticket" });
    expect(screen.getByTestId("factory-ticket-main").scrollTop).toBe(180);
  });

  it("lets a linked activity event take precedence over the saved ticket reading position", async () => {
    serve({ owned: true, level: LEVEL_READ });
    saveScrollTop(JSON.stringify(["factory-ticket", PROJECT_ID, TICKET_ID]), 240);
    const scroll = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {
      screen.getByTestId("factory-ticket-main").scrollTop = 80;
    });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&event=1`);
    await waitFor(() => expect(scroll).toHaveBeenCalledOnce());
    await act(
      () =>
        new Promise<void>((resolve) => {
          requestAnimationFrame(() => resolve());
        }),
    );
    expect(screen.getByTestId("factory-ticket-main").scrollTop).toBe(80);
  });

  it("restores the selected stage's scroll after phone and desktop lane presentations", async () => {
    viewport.phone = true;
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {},
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    serve({ owned: true, level: LEVEL_READ });
    const client = renderHome(true);
    await screen.findByRole("link", { name: /Fix the login redirect/ });
    const scroller = () => screen.getByTestId("factory-lane-open").lastElementChild!;
    scroller().scrollTop = 240;
    fireEvent.scroll(scroller());
    await act(async () => {
      viewport.phone = false;
      client.setQueryData<FactorySettings>(
        factoryKeys.settings(PROJECT_ID),
        (settings) => settings && { ...settings, mandate: "desktop" },
      );
    });
    await waitFor(() => expect(screen.queryByRole("tablist", { name: "Lanes" })).toBeNull());
    expect(scroller().scrollTop).toBe(240);
    fireEvent.pointerDown(scroller());
    scroller().scrollTop = 120;
    fireEvent.scroll(scroller());
    await act(async () => {
      viewport.phone = true;
      client.setQueryData<FactorySettings>(
        factoryKeys.settings(PROJECT_ID),
        (settings) => settings && { ...settings, mandate: "phone" },
      );
    });
    expect(await screen.findByRole("tab", { selected: true })).toHaveTextContent("Open");
    expect(scroller().scrollTop).toBe(120);
    viewport.phone = false;
  });

  it.each([false, true])(
    "uses the phone page width and returns Back to the mounted board context (search=%s)",
    async (search) => {
      viewport.phone = true;
      vi.mocked(useProjectFolderMenu).mockReturnValue({
        actions: {},
        dialogs: null,
      } as unknown as ReturnType<typeof useProjectFolderMenu>);
      serve({
        owned: true,
        level: LEVEL_READ,
        override: (_method, path) => {
          if (path.endsWith("/tickets/search"))
            return [
              200,
              {
                data: [{ ...ticket(), match: { field: "title", snippet: "" } }],
                next_cursor: null,
              },
            ];
          return undefined;
        },
      });
      renderHome(true);
      const laneBoard = await screen.findByTestId("factory-ticket-board");
      if (search) {
        act(() => useProjectBoardSearchStore.getState().setQuery("login"));
        await screen.findByTestId("factory-ticket-search-result");
        expect(laneBoard).not.toBeInTheDocument();
      }
      const board = search ? screen.getByTestId("factory-ticket-search-results") : laneBoard;
      const card = await within(board).findByRole("link", { name: /Fix the login redirect/ });
      const scroller = search ? board : screen.getByTestId("factory-lane-open").lastElementChild!;
      fireEvent.pointerDown(scroller);
      scroller.scrollTop = 160;
      fireEvent.scroll(scroller);
      act(() => card.focus());
      fireEvent.click(card);
      const panel = await screen.findByTestId("factory-ticket-panel");
      expect(board).not.toBeVisible();
      if (!search) {
        scroller.scrollTop = 0;
        fireEvent.scroll(scroller);
      }
      const aside = screen.getByRole("complementary", { name: "Ticket" });
      expect(aside).toHaveClass("w-full", "flex-1");
      expect(aside).not.toHaveClass("pr-4", "pl-4");
      expect(aside).toHaveFocus();
      expect(
        await within(panel).findByRole("button", { name: "Copy link to ticket" }),
      ).toBeVisible();
      const reading = screen.getByTestId("factory-ticket-main");
      fireEvent.pointerDown(reading);
      reading.scrollTop = 200;
      fireEvent.scroll(reading);
      const back = within(panel).getByRole("link", { name: "Back to board" });
      expect(back).toHaveAttribute("href", "/projects/Payments");
      back.focus();
      fireEvent.click(back);
      expect(
        screen.getByTestId(search ? "factory-ticket-search-results" : "factory-ticket-board"),
      ).toBe(board);
      expect(board).toBeVisible();
      if (!search) expect(screen.getByRole("tab", { selected: true })).toHaveTextContent("Open");
      expect(scroller.scrollTop).toBe(160);
      expect(card).toHaveFocus();
      fireEvent.click(screen.getByRole("button", { name: "Back once" }));
      await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
      expect(screen.getByTestId("location")).not.toHaveTextContent("ticket=");
      fireEvent.click(card);
      await screen.findByRole("button", { name: "Copy link to ticket" });
      expect(screen.getByTestId("factory-ticket-main").scrollTop).toBe(200);
      viewport.phone = false;
    },
  );

  it("keeps an existing side chat and its input mounted when resizing to a phone", async () => {
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {},
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    serve({ owned: true, level: LEVEL_READ });
    const client = renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&chat=lead-1`);
    const message = await screen.findByRole("textbox", { name: "Message" });
    fireEvent.change(message, { target: { value: "Unsent side chat" } });
    message.focus();
    const resize = async (phone: boolean) => {
      await act(async () => {
        viewport.phone = phone;
        client.setQueryData<FactorySettings>(
          factoryKeys.settings(PROJECT_ID),
          (settings) => settings && { ...settings, mandate: String(phone) },
        );
      });
    };
    await resize(true);
    await waitFor(() =>
      expect(screen.getByRole("complementary", { name: "Ticket" })).toHaveClass("w-full"),
    );
    expect(screen.getByRole("textbox", { name: "Message" })).toBe(message);
    expect(message).toHaveValue("Unsent side chat");
    expect(message).toHaveFocus();
    expect(screen.getByTestId("factory-ticket-panel")).not.toBeVisible();
    await resize(false);
    await waitFor(() =>
      expect(screen.getByRole("complementary", { name: "Ticket" })).not.toHaveClass("w-full"),
    );
    expect(screen.getByRole("textbox", { name: "Message" })).toBe(message);
    expect(message).toHaveFocus();
  });

  it("keeps a failed description save visible when changing the stage", async () => {
    let refuseStage = true;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, _path, body) => {
        if (method !== "PATCH") return undefined;
        if ("description" in (body as object)) {
          return [409, { error: { code: "conflict", message: "Description save refused" } }];
        }
        return refuseStage
          ? [409, { error: { code: "conflict", message: "Stage update refused" } }]
          : undefined;
      },
    });
    renderHome(true);
    const panel = await openTicketCard();
    fireEvent.click(await within(panel).findByRole("button", { name: "Edit description" }));
    const description = within(panel).getByRole("textbox", { name: "Description" });
    fireEvent.change(description, { target: { value: "Keep unsaved edit" } });
    fireEvent.click(within(panel).getByRole("button", { name: "Save" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent("Description save refused");
    const stage = within(panel).getByRole("combobox", { name: "Stage" });
    fireEvent.keyDown(stage, { key: "ArrowDown" });
    fireEvent.click(await screen.findByRole("option", { name: "Done" }));
    await within(panel).findByText(/Stage update refused/);
    expect(within(panel).getAllByRole("alert")).toHaveLength(2);

    refuseStage = false;
    fireEvent.keyDown(stage, { key: "ArrowDown" });
    fireEvent.click(await screen.findByRole("option", { name: "Done" }));
    await waitFor(() => expect(within(panel).queryByText(/Stage update refused/)).toBeNull());
    expect(within(panel).getByRole("alert")).toHaveTextContent("Description save refused");
    expect(within(panel).getByRole("textbox", { name: "Description" })).toBe(description);
    expect(description).toHaveValue("Keep unsaved edit");
  });

  it("restores the ticket when opening the composer without losing mounted drafts", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true);
    const panel = await openTicketCard();
    const comment = await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.change(comment, { target: { value: "Keep ticket draft" } });
    fireEvent.click(within(panel).getByRole("button", { name: "Expand ticket" }));
    const board = screen.getByTestId("factory-ticket-board");
    const boardAndComposer = board.closest("[hidden]");
    expect(boardAndComposer).toHaveAttribute("hidden");

    act(() => useProjectComposerStore.getState().setOpen(true));
    const composer = screen.getByTestId("project-floating-composer");
    expect(boardAndComposer).not.toHaveAttribute("hidden");
    expect(within(panel).getByRole("button", { name: "Expand ticket" })).toBeInTheDocument();
    expect(boardAndComposer).toContainElement(composer);

    fireEvent.click(within(panel).getByRole("button", { name: "Expand ticket" }));
    expect(boardAndComposer).toHaveAttribute("hidden");
    expect(screen.queryByTestId("project-floating-composer")).toBeNull();
    expect(useProjectComposerStore.getState().open).toBe(false);
    act(() => useProjectComposerStore.getState().setOpen(true));
    expect(boardAndComposer).not.toHaveAttribute("hidden");
    expect(within(panel).getByRole("textbox", { name: "Comment" })).toBe(comment);
    expect(comment).toHaveValue("Keep ticket draft");
  });

  // The same editors must survive regrouping; remounts can silently discard drafts and focus.
  it("preserves description and comment drafts and keeps property errors in the main column", async () => {
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    let panelWidth = 899;
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(() => panelWidth);
    const pullRequestsPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}/pull-requests`;
    const attachmentFile = {
      id: "layout-notes",
      filename: "layout-notes.txt",
      title: "Layout notes",
      description: "",
      kind: "upload",
      content_type: "text/plain",
      bytes: 12,
      created_at: 0,
      ticket_id: TICKET_ID,
      folder: "",
      user_id: null,
      session_id: null,
      url: `/v1/projects/${PROJECT_ID}/files/layout-notes/content`,
    };
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`) {
          return [200, ticket({ number: 1495 })];
        }
        if (method === "GET" && path.endsWith(`/${TICKET_ID}/attachments`)) {
          return [
            200,
            {
              data: [
                {
                  event_id: "layout-output",
                  position: 1,
                  output: { type: "file", file_id: attachmentFile.id },
                  file: attachmentFile,
                },
              ],
              next_cursor: null,
            },
          ];
        }
        if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/files/layout-notes`)
          return [200, attachmentFile];
        if (method === "GET" && path.endsWith("/layout-notes/comments"))
          return [200, { data: [], next_cursor: null }];
        if (method === "GET" && path === attachmentFile.url)
          return [200, new Response("Review notes", { headers: { "Content-Type": "text/plain" } })];
        if (method === "GET" && path === pullRequestsPath) {
          return [200, { object: "list", data: [], next_cursor: null }];
        }
        return method === "PATCH"
          ? [409, { error: { code: "conflict", message: "Stage update refused" } }]
          : undefined;
      },
    });
    const client = renderHome(true);
    const panel = await openTicketCard();
    const editDescription = await within(panel).findByRole("button", { name: "Edit description" });
    const content = within(panel).getByTestId("factory-ticket-content");
    expect(within(content).getByRole("heading", { name: "Fix the login redirect" })).toBeVisible();
    expect(within(content).getByRole("button", { name: "Copy T-1495" })).toBeVisible();
    const details = within(panel).getByRole("region", { name: "Ticket details" });
    expect(within(details).getByRole("combobox", { name: "Stage" })).toBeVisible();
    expect(within(details).getByTestId("factory-ticket-assignee")).toBeVisible();
    const attachments = await within(panel).findByRole("region", { name: "Attachments" });
    const descriptionSection = editDescription.closest("section")!;
    expect(
      descriptionSection.compareDocumentPosition(attachments) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    fireEvent.click(editDescription);
    const title = within(content).getByRole("heading", { name: "Fix the login redirect" });
    const description = within(panel).getByRole("textbox", { name: "Description" });
    expect(within(panel).queryByRole("textbox", { name: "Title" })).toBeNull();
    const comment = within(panel).getByRole("textbox", { name: "Comment" });
    const mainScroller = within(panel).getByTestId("factory-ticket-main");
    const footer = within(panel).getByTestId("factory-ticket-footer");
    expect(footer).toContainElement(comment);
    expect(mainScroller).not.toContainElement(footer);
    expect(mainScroller.parentElement).toBe(footer.parentElement);
    fireEvent.change(description, { target: { value: "Unsaved description" } });
    fireEvent.change(comment, { target: { value: "Unsaved comment" } });
    const pullRequests = await within(panel).findByRole("region", { name: "Pull requests" });
    fireEvent.click(within(pullRequests).getByRole("button", { name: "Attach PR" }));
    const pullRequestUrl = (await within(pullRequests).findByRole("textbox", {
      name: "Pull request URL",
    })) as HTMLInputElement;
    fireEvent.change(pullRequestUrl, {
      target: { value: "https://github.com/example/repo/pull/7" },
    });
    act(() => {
      pullRequestUrl.focus();
      pullRequestUrl.setSelectionRange(8, 26);
    });
    const board = screen.getByTestId("factory-ticket-board");
    const aside = screen.getByRole("complementary", { name: "Ticket" });
    const separator = screen.getByRole("separator", { name: "Resize ticket panel" });
    const initialWidth = Number(separator.getAttribute("aria-valuenow"));
    description.focus();
    fireEvent.keyDown(separator, { key: "ArrowLeft" });
    expect(separator).toHaveAttribute("aria-valuenow", String(initialWidth + 20));
    expect(aside).toHaveStyle({ width: `${initialWidth + 20}px` });
    expect(description).toHaveFocus();
    expect(readPanelSizePreference("factoryTicketPanelWidthPx")).toBe(initialWidth + 20);
    board.scrollLeft = 123;
    act(() => {
      pullRequestUrl.focus();
      pullRequestUrl.setSelectionRange(8, 26);
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Expand ticket" }));
    const expectPullRequestDraft = () => {
      expect(within(panel).getByRole("textbox", { name: "Pull request URL" })).toBe(pullRequestUrl);
      expect(pullRequestUrl).toHaveValue("https://github.com/example/repo/pull/7");
      expect(pullRequestUrl).toHaveFocus();
      expect(pullRequestUrl).toHaveProperty("selectionStart", 8);
      expect(pullRequestUrl).toHaveProperty("selectionEnd", 26);
    };
    const resizePanel = async (width: number) => {
      panelWidth = width;
      await act(async () => {
        client.setQueryData<FactorySettings>(
          factoryKeys.settings(PROJECT_ID),
          (settings) => settings && { ...settings, mandate: `panel width ${width}` },
        );
      });
      await waitFor(() => expect(panel).toHaveAttribute("data-columns", width >= 900 ? "2" : "1"));
    };
    expect(screen.queryByRole("separator", { name: "Resize ticket panel" })).toBeNull();
    expect(aside.style.width).toBe("");
    expect(within(panel).queryByRole("complementary", { name: "Ticket properties" })).toBeNull();
    expectPullRequestDraft();
    await resizePanel(900);
    const properties = await within(panel).findByRole("complementary", {
      name: "Ticket properties",
    });
    expect(within(panel).getByTestId("factory-ticket-content")).toBe(content);
    expect(content).toContainElement(title);
    expect(properties).toContainElement(details);
    expect(mainScroller).not.toContainElement(properties);
    expect(mainScroller.parentElement?.parentElement).toContainElement(properties);
    expect(within(panel).getByTestId("factory-ticket-footer")).toBe(footer);
    expect(footer).toContainElement(comment);
    const expandedAttachments = within(properties).getByRole("region", { name: "Attachments" });
    expect(expandedAttachments).toBe(attachments);
    expect(
      pullRequests.compareDocumentPosition(expandedAttachments) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expectPullRequestDraft();
    const attachmentButton = within(expandedAttachments).getByRole("button", {
      name: /Layout notes/,
    });
    const focusAttachment = attachmentButton.focus.bind(attachmentButton);
    vi.spyOn(attachmentButton, "focus").mockImplementation((options) => {
      if (attachmentButton.isConnected && !attachmentButton.closest("[hidden], .hidden")) {
        focusAttachment(options);
      }
    });
    act(() => attachmentButton.focus());
    await resizePanel(899);
    expect(attachmentButton).toHaveFocus();
    await resizePanel(900);
    expect(attachmentButton).toHaveFocus();
    fireEvent.click(attachmentButton);
    const fileDialog = await screen.findByRole("dialog", { name: "Layout notes" });
    expect(await within(fileDialog).findByText("Review notes")).toBeVisible();
    const fileComment = within(fileDialog).getByRole("textbox", { name: "File comment" });
    fireEvent.change(fileComment, { target: { value: "Keep attachment review draft" } });
    await resizePanel(899);
    expect(screen.getByRole("dialog", { name: "Layout notes" })).toBe(fileDialog);
    expect(fileComment).toHaveValue("Keep attachment review draft");
    await resizePanel(900);
    expect(screen.getByRole("dialog", { name: "Layout notes" })).toBe(fileDialog);
    expect(fileComment).toHaveValue("Keep attachment review draft");
    fireEvent.click(within(fileDialog).getByRole("button", { name: "Close" }));
    act(() => {
      pullRequestUrl.focus();
      pullRequestUrl.setSelectionRange(8, 26);
    });
    expect(within(content).getByRole("button", { name: "Copy T-1495" })).toBeVisible();
    expectPullRequestDraft();
    expect(within(properties).getByText("Requested by")).toBeInTheDocument();
    expect(within(properties).getByText("Owner", { selector: "dt" })).toBeVisible();
    expect(within(properties).getByText("Unavailable on this server")).toBeVisible();
    expect(within(properties).queryByText("Cost")).toBeNull();
    fireEvent.keyDown(within(properties).getByRole("combobox", { name: "Stage" }), {
      key: "ArrowDown",
    });
    fireEvent.click(await screen.findByRole("option", { name: "Done" }));
    expect(
      await within(screen.getByTestId("factory-ticket-main")).findByRole("alert"),
    ).toHaveTextContent("Stage update refused");
    expect(within(properties).queryByRole("alert")).toBeNull();
    act(() => {
      pullRequestUrl.focus();
      pullRequestUrl.setSelectionRange(8, 26);
    });
    await resizePanel(899);
    await waitFor(() =>
      expect(within(panel).queryByRole("complementary", { name: "Ticket properties" })).toBeNull(),
    );
    expectPullRequestDraft();
    const narrowAttachments = within(panel).getByRole("region", { name: "Attachments" });
    expect(
      descriptionSection.compareDocumentPosition(narrowAttachments) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    fireEvent.click(within(panel).getByRole("button", { name: "Restore ticket panel" }));
    expect(screen.getByTestId("factory-ticket-board")).toBe(board);
    expectPullRequestDraft();
    expect(
      descriptionSection.compareDocumentPosition(
        within(panel).getByRole("region", { name: "Attachments" }),
      ) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(board.scrollLeft).toBe(123);
    expect(aside).toHaveStyle({ width: `${initialWidth + 20}px` });
    expect(within(panel).getByRole("textbox", { name: "Description" })).toBe(description);
    expect(description).toHaveValue("Unsaved description");
    expect(within(content).getByRole("heading", { name: "Fix the login redirect" })).toBe(title);
    expect(within(content).getByRole("button", { name: "Copy T-1495" })).toBeVisible();
    expect(within(panel).getByRole("textbox", { name: "Comment" })).toBe(comment);
    expect(comment).toHaveValue("Unsaved comment");
    expect(within(panel).getByRole("alert")).toHaveTextContent("Stage update refused");
  });

  it.each([309, undefined])(
    "shows card number %s without changing the legacy card",
    async (number) => {
      serve({
        owned: true,
        level: LEVEL_READ,
        override: (method, path, _body, url) =>
          method === "GET" &&
          path === `/v1/projects/${PROJECT_ID}/tickets` &&
          url.searchParams.get("stage_id") === "open"
            ? [
                200,
                {
                  object: "list",
                  data: [ticket({ number })],
                  next_cursor: null,
                },
              ]
            : undefined,
      });
      renderHome(true);
      const card = await screen.findByTestId("factory-ticket-card");
      if (number === undefined)
        expect(within(card.parentElement!).queryByTestId("factory-ticket-number")).toBeNull();
      else
        expect(within(card.parentElement!).getByTestId("factory-ticket-number")).toHaveTextContent(
          `T-${number}`,
        );
    },
  );

  // Numbered and legacy tickets share navigation; their full bar label must survive truncation.
  it.each([309, undefined])(
    "names ticket %s and preserves navigation through expansion",
    async (number) => {
      serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (method, path) =>
          method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`
            ? [200, ticket({ number })]
            : undefined,
      });
      renderHome(true, `/projects/Payments?filter=open&ticket=${TICKET_ID}`);
      const panel = await screen.findByTestId("factory-ticket-panel");
      const fullLabel = `${number == null ? "" : `T-${number} · `}Open · Fix the login redirect`;
      const bar = await within(panel).findByTitle(fullLabel);
      expect(bar).toHaveTextContent(fullLabel);
      expect(
        within(panel).getByRole("heading", { name: "Fix the login redirect" }),
      ).toBeInTheDocument();
      if (number === undefined) {
        expect(within(panel).queryByRole("button", { name: /Copy T-/ })).toBeNull();
      } else {
        expect(within(panel).getByRole("button", { name: `Copy T-${number}` })).toBeVisible();
      }
      expect(
        within(within(panel).getByTestId("factory-ticket-content")).getByRole("button", {
          name: "Edit title",
        }),
      ).toBeInTheDocument();
      fireEvent.click(within(panel).getByRole("button", { name: "Expand ticket" }));
      expect(within(panel).getByTitle(fullLabel)).toBe(bar);
      expect(within(panel).getByRole("link", { name: "Board" })).toHaveAttribute(
        "href",
        "/projects/Payments?filter=open",
      );
      fireEvent.keyDown(window, { key: "Escape" });
      expect(within(panel).getByRole("button", { name: "Expand ticket" })).toBeInTheDocument();
      fireEvent.click(within(panel).getByRole("button", { name: "Expand ticket" }));
      fireEvent.click(within(panel).getByRole("link", { name: "Board" }));
      await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
      expect(screen.getByTestId("location")).toHaveTextContent("/projects/Payments?filter=open");
      fireEvent.click(screen.getByRole("link", { name: /Fix the login redirect/ }));
      const reopened = await screen.findByTestId("factory-ticket-panel");
      expect(
        await within(reopened).findByRole("button", { name: "Expand ticket" }),
      ).toBeInTheDocument();
      fireEvent.keyDown(window, { key: "Escape" });
      await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
    },
  );

  it.each([
    { level: LEVEL_EDIT, canEdit: true },
    { level: LEVEL_READ, canEdit: false },
  ])("keeps Stage and Reopen together at level $level", async ({ level, canEdit }) => {
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(900);
    const recorded = serve({
      owned: false,
      level,
      override: (method, path) =>
        path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}` && method === "GET"
          ? [200, ticket({ stage_id: "done" })]
          : undefined,
    });
    renderHome(true);
    const panel = await openTicketCard();
    fireEvent.click(await within(panel).findByRole("button", { name: "Expand ticket" }));
    const row = within(panel).getByTestId("factory-ticket-stage");
    expect(row).not.toHaveClass("flex-wrap");
    if (canEdit) {
      expect(within(row).getByRole("combobox", { name: "Stage" })).toHaveClass("min-w-0");
      fireEvent.click(within(row).getByRole("button", { name: /Reopen/ }));
      await waitFor(() =>
        expect(recorded).toContainEqual({
          method: "PATCH",
          path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
          body: { stage_id: "open" },
        }),
      );
    } else {
      expect(within(row).getByText("Done")).toBeInTheDocument();
      expect(within(row).queryByRole("button", { name: /Reopen/ })).toBeNull();
      expect(recorded.some((request) => request.method === "PATCH")).toBe(false);
    }
  });
});

describe("Factory project home gate", () => {
  it.each([
    [false, "?tab=rules", "Payments · Config"],
    [true, "", "Payments · Board"],
  ])(
    "waits for server capabilities before mounting a board (factory=%s)",
    async (factory, search, loadingTitle) => {
      const recorded = serve({ owned: true, level: LEVEL_READ });
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      function Home({ loading }: { loading: boolean }) {
        return (
          <QueryClientProvider client={client}>
            <TooltipProvider>
              <CapabilitiesProvider
                info={
                  loading
                    ? "loading"
                    : { ...FALLBACK_SERVER_INFO, features: { factory }, factory_available: factory }
                }
              >
                <MemoryRouter initialEntries={[`/projects/Payments${search}`]}>
                  <Routes>
                    <Route
                      path="/projects/:projectName"
                      element={
                        <>
                          <ProjectHomeHeaderActions projectName="Payments" />
                          <ProjectHomePage />
                        </>
                      }
                    />
                  </Routes>
                </MemoryRouter>
              </CapabilitiesProvider>
            </TooltipProvider>
          </QueryClientProvider>
        );
      }
      const view = render(<Home loading />);
      expect(screen.getByLabelText("Loading project")).toBeInTheDocument();
      // Until the settings load, the tab names the view the link asks for.
      expect(document.title).toBe(loadingTitle);
      expect(screen.queryByTestId("sessions-board")).toBeNull();
      expect(recorded).toEqual([]);
      view.rerender(<Home loading={false} />);
      expect(
        await screen.findByTestId(factory ? "factory-ticket-board" : "sessions-board"),
      ).toBeInTheDocument();
    },
  );

  it.each([
    "/projects/Payments",
    "/projects/Payments?view=files",
    "/projects/Payments?tab=summary&section=spend",
    "/projects/Payments?tab=rules&rules_section=tools",
    `/projects/Payments?view=files&ticket=${TICKET_ID}`,
  ])(
    "keeps the sessions board and makes no Factory request while the flag is off: %s",
    async (entry) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const recorded = serve({ owned: true, level: LEVEL_MANAGE, betaAvailable: true });
      renderHome(false, entry);
      expect(screen.getByTestId("sessions-board")).toBeVisible();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(31_000);
      });
      expect(factoryRequests(recorded)).toEqual([]);
      expect(screen.queryByTestId("factory-ticket-board")).toBeNull();
      expect(screen.queryByRole("button", { name: /^Filter tickets/ })).toBeNull();
      expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
      expect(screen.queryByRole("tab", { name: "Files" })).toBeNull();
      expect(screen.queryByRole("region", { name: "Project files" })).toBeNull();
      expect(screen.queryByRole("region", { name: "Attachments" })).toBeNull();
      expect(screen.queryByRole("link", { name: "Config" })).toBeNull();
      expect(screen.queryByRole("navigation", { name: "Config sections" })).toBeNull();
    },
  );

  it("lets a shared grantee enter when only the owner has the personal Factory flag", async () => {
    serve({ owned: false, level: LEVEL_READ });
    renderHome(false, undefined, { factoryAvailable: true });
    expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
  });

  it("does not probe owned projects when the owner's personal Factory flag is off", async () => {
    const recorded = serve({ owned: true, level: LEVEL_MANAGE });
    renderHome(false, undefined, { factoryAvailable: true });
    expect(await screen.findByTestId("sessions-board")).toBeInTheDocument();
    expect(factoryRequests(recorded)).toEqual([]);
  });

  it.each([{ detail: "Not Found" }, { error: { code: "not_found", message: "Not found" } }])(
    "keeps tickets usable when an older Factory server lacks file routes: %j",
    async (unmatched) => {
      serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (_method, path) =>
          /\/files(?:\/|$)|\/attachments$/.test(path) ? [404, unmatched] : undefined,
      });
      renderHome(true);
      const panel = await openTicketCard();
      expect(await within(panel).findByText("It loops after sign-in.")).toBeInTheDocument();
      await waitFor(() =>
        expect(within(panel).queryByRole("region", { name: "Attachments" })).toBeNull(),
      );
      expect(within(panel).queryByRole("button", { name: "Retry attachments" })).toBeNull();
      expect(within(panel).getByRole("button", { name: "Edit title" })).toBeInTheDocument();
      expect(within(panel).getByRole("button", { name: "Edit description" })).toBeInTheDocument();
      fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
      fireEvent.click(screen.getByRole("tab", { name: "Files" }));
      expect(
        await screen.findByText("Files are not available on this server."),
      ).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Upload" })).toBeNull();
      expect(screen.queryByLabelText("Upload project file")).toBeNull();
      expect(screen.queryByRole("button", { name: "New" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Retry files" })).toBeNull();
    },
  );

  it.each([false, undefined])(
    "keeps sessions without Factory requests when runtime availability is %s",
    async (factoryAvailable) => {
      const recorded = serve({ owned: true, level: LEVEL_MANAGE });
      renderHome(true, undefined, { factoryAvailable });
      expect(await screen.findByTestId("sessions-board")).toBeInTheDocument();
      expect(factoryRequests(recorded)).toEqual([]);
    },
  );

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
    expect(await screen.findByRole("region", { name: "Done" })).toHaveTextContent(
      "Nothing in Done right now.",
    );
  });

  it("offers filing with the first stage's clear empty state", async () => {
    let openTickets: ReturnType<typeof ticket>[] = [];
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path, _body, url) =>
        method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets`
          ? [
              200,
              {
                object: "list",
                data: url.searchParams.get("stage_id") === "open" ? openTickets : [],
                next_cursor: null,
              },
            ]
          : undefined,
    });
    const client = renderHome(true);

    const open = await screen.findByRole("region", { name: "Open" });
    expect(await within(open).findByText("Nothing new right now.")).toBeVisible();
    expect(
      within(await screen.findByRole("region", { name: "Done" })).queryByRole("button", {
        name: "New ticket",
      }),
    ).toBeNull();
    fireEvent.click(await within(open).findByRole("button", { name: "New ticket" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "Keep this ticket draft" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
      target: { value: "The lane can fill while this stays open." },
    });
    openTickets = [ticket({ title: "Filed meanwhile" })];
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT_ID) });
    });
    expect(await within(open).findByText("Filed meanwhile")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "New ticket" })).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Keep this ticket draft");
    expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(
      "The lane can fill while this stays open.",
    );
  });
});

describe("Factory ticket label picker", () => {
  it.each([
    {
      assignee: { key: "assignee", value: "Engineer 2", identity_id: "engineer-2" },
      submittedValue: "engineer-2",
      storedValue: "identity:engineer-2",
    },
    {
      assignee: {
        key: "assignee",
        value: "Project Lead",
        identity_id: "00000000000000000000000000000001",
      },
      submittedValue: "orchestrator",
      storedValue: "identity:00000000000000000000000000000001",
    },
    {
      assignee: { key: "assignee", value: "lee.park@example.test" },
      submittedValue: "lee.park@example.test",
      storedValue: "lee.park@example.test",
    },
  ])(
    "shows separate label fields and round-trips $assignee.value through the picker",
    async ({ assignee, submittedValue, storedValue }) => {
      const user = userEvent.setup();
      const longValue = "upstream half is T-329 and the managed PR passes after the sync";
      let labels = [
        { key: "priority", value: "soon" },
        { key: "waiting", value: longValue },
        { key: "assignee", value: storedValue },
      ];
      const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
      let release: (() => void) | undefined;
      const recorded = serve({
        owned: false,
        level: LEVEL_EDIT,
        override: async (method, path, body) => {
          if (path !== ticketPath) return undefined;
          if (method === "PATCH") {
            const edit = body as {
              add_labels?: { key: string; value: string }[];
              remove_labels?: string[];
            };
            if (edit.add_labels?.[0]?.key === "owner") {
              await new Promise<void>((resolve) => {
                release = resolve;
              });
            }
            labels = labels.filter((label) => !edit.remove_labels?.includes(label.key));
            for (const added of edit.add_labels ?? []) {
              const stored =
                added.key === "assignee" && added.value === submittedValue
                  ? { key: added.key, value: storedValue }
                  : added;
              labels = labels.filter((label) => label.key !== added.key).concat(stored);
            }
          }
          return [
            200,
            ticket({
              labels: labels.map((label) =>
                label.key === "assignee" && label.value === storedValue ? assignee : label,
              ),
            }),
          ];
        },
      });
      renderHome(true);
      const panel = await openTicketCard();
      await within(panel).findByText("priority: soon");
      const longChip = within(panel).getByText(`waiting: ${longValue}`);
      expect(longChip).toHaveClass("truncate");
      longChip.closest<HTMLElement>("[tabindex='0']")?.focus();
      expect(await screen.findByRole("tooltip")).toHaveTextContent(`waiting: ${longValue}`);
      const trigger = within(panel).getByRole("button", { name: "Add or remove labels" });
      await user.click(trigger);
      expect(screen.queryByPlaceholderText("Change or add labels…")).toBeNull();
      const priority = screen.getByRole("option", { name: "priority: soon" });
      expect(within(priority).getByText("priority", { exact: true })).toBeInTheDocument();
      expect(within(priority).getByText("soon", { exact: true })).toBeInTheDocument();
      const waiting = screen.getByRole("option", { name: `waiting: ${longValue}` });
      const waitingKey = within(waiting).getByText("waiting", { exact: true });
      expect(waitingKey).toHaveClass("shrink-0", "max-w-1/2");
      expect(waitingKey).not.toHaveClass("truncate");
      expect(within(waiting).getByText(longValue)).toHaveAttribute("title", longValue);
      await user.click(priority);
      await waitFor(() => expect(priority).toHaveAttribute("aria-checked", "false"));
      await user.click(priority);
      await waitFor(() => expect(priority).toHaveAttribute("aria-checked", "true"));
      const assigneeRow = screen.getByRole("option", { name: `assignee: ${assignee.value}` });
      await user.click(assigneeRow);
      await waitFor(() => expect(assigneeRow).toHaveAttribute("aria-checked", "false"));
      await user.click(assigneeRow);
      await waitFor(() => expect(assigneeRow).toHaveAttribute("aria-checked", "true"));
      expect(
        recorded
          .filter((request) => request.method === "PATCH")
          .slice(-2)
          .map((request) => request.body),
      ).toEqual([
        { remove_labels: ["assignee"] },
        { add_labels: [{ key: "assignee", value: submittedValue }] },
      ]);
      expect(labels.find((label) => label.key === "assignee")).toEqual({
        key: "assignee",
        value: storedValue,
      });
      const key = screen.getByRole("textbox", { name: "Key" });
      const value = screen.getByRole("textbox", { name: "Value" });
      expect(screen.getByRole("button", { name: "Add" })).toBeDisabled();
      await user.type(key, "owner");
      await user.type(value, "payments{Enter}");
      await waitFor(() => expect(release).toBeDefined());
      // Edits made while the save is pending stay in the form.
      await user.type(value, " team");
      release?.();
      await within(panel).findByText("owner: payments");
      expect(value).toHaveValue("payments team");
      await user.clear(key);
      await user.clear(value);
      await user.type(key, "priority");
      expect(screen.getByText("Replaces priority: soon")).toBeInTheDocument();
      await user.type(screen.getByRole("textbox", { name: "Value" }), "later");
      await user.click(screen.getByRole("button", { name: "Add" }));
      await within(panel).findByText("priority: later");
      expect(
        recorded.filter((request) => request.method === "PATCH").map((request) => request.body),
      ).toEqual([
        { remove_labels: ["priority"] },
        { add_labels: [{ key: "priority", value: "soon" }] },
        { remove_labels: ["assignee"] },
        { add_labels: [{ key: "assignee", value: submittedValue }] },
        { add_labels: [{ key: "owner", value: "payments" }] },
        { add_labels: [{ key: "priority", value: "later" }] },
      ]);
      await user.keyboard("{Escape}");
      await waitFor(() => expect(trigger).toHaveFocus());
    },
  );

  it("moves between label rows with arrows, toggles with Space and Enter, and closes on Escape", async () => {
    const user = userEvent.setup();
    let labels = [
      { key: "review-owner", value: "" },
      { key: "owner", value: "" },
    ];
    const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
    const recorded = serve({
      owned: false,
      level: LEVEL_EDIT,
      override: (method, path, body) => {
        if (path !== ticketPath) return undefined;
        if (method === "PATCH") {
          const edit = body as { remove_labels?: string[]; add_labels?: typeof labels };
          labels = labels.filter((label) => !edit.remove_labels?.includes(label.key));
          labels = labels.concat(edit.add_labels ?? []);
        }
        return [200, ticket({ labels })];
      },
    });
    renderHome(true);
    const panel = await openTicketCard();
    await within(panel).findByText("review-owner");
    const trigger = within(panel).getByRole("button", { name: "Add or remove labels" });
    await user.click(trigger);
    await user.tab();
    await user.tab();
    await user.keyboard("{ArrowDown} ");
    const owner = screen.getByRole("option", { name: "owner" });
    await waitFor(() => expect(owner).toHaveAttribute("aria-checked", "false"));
    await user.keyboard("{Enter}");
    await waitFor(() => expect(owner).toHaveAttribute("aria-checked", "true"));
    await user.keyboard("{ArrowUp}");
    expect(screen.getByRole("option", { name: "review-owner" })).toHaveFocus();
    await user.type(screen.getByRole("textbox", { name: "Key" }), "context{Enter}");
    await within(panel).findByText("context");
    expect(recorded.filter((request) => request.method === "PATCH").map((r) => r.body)).toEqual([
      { remove_labels: ["owner"] },
      { add_labels: [{ key: "owner", value: "" }] },
      { add_labels: [{ key: "context", value: "" }] },
    ]);
    await user.keyboard("{Escape}");
    await waitFor(() => expect(trigger).toHaveFocus());
  });
});

describe("Factory ticket assignee", () => {
  const assignee = { key: "assignee", value: "Engineer 2", identity_id: "engineer-2" };
  it.each([
    { who: "an editor", level: LEVEL_EDIT, labels: [assignee, { key: "kind", value: "ux" }] },
    { who: "a viewer", level: LEVEL_READ, labels: [assignee] },
  ])(
    "shows $who the assignee in the Assignee row, not as a labels-row pill",
    async ({ level, labels }) => {
      const roster = serveRoster({ id: "engineer-2", name: "Engineer 2" });
      serve({
        owned: true,
        level,
        override: (method, path, _body, url) => {
          if (method !== "GET") return undefined;
          if (path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`)
            return [200, ticket({ labels })];
          if (
            path === `/v1/projects/${PROJECT_ID}/tickets` &&
            url.searchParams.get("stage_id") === "open"
          )
            return [200, { object: "list", data: [ticket({ labels })], next_cursor: null }];
          return roster(method, path);
        },
      });
      renderHome(true);
      const panel = await openTicketCard();
      const details = await within(panel).findByRole("region", { name: "Ticket details" });
      const assigneeRow = within(details).getByTestId("factory-ticket-assignee");
      if (level === LEVEL_EDIT) {
        await waitFor(() =>
          expect(within(assigneeRow).getByRole("combobox", { name: "Assignee" })).toHaveTextContent(
            "Engineer 2",
          ),
        );
        const labelsRow = within(details).getByTestId("factory-ticket-labels");
        expect(labelsRow).toHaveTextContent("kind: ux");
        expect(labelsRow).not.toHaveTextContent("Engineer 2");
      } else {
        expect(assigneeRow).toHaveTextContent("Engineer 2");
        // With the assignee as its only label, a viewer's panel has no empty labels row.
        expect(within(details).queryByTestId("factory-ticket-labels")).toBeNull();
      }
    },
  );
});

describe("Factory ticket owner", () => {
  it("pages existing people, refuses stale changes and keeps mounted drafts through handoff", async () => {
    identity.owner = "owner@example.com";
    let owner = "owner@example.com";
    let refuse = true;
    let reloadFails = false;
    const target = "next@example.test";
    const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
    const recorded = serve({
      owned: true,
      level: LEVEL_MANAGE,
      extraSettings: () => ({ ticket_owner_handoffs: true }),
      override: (method, path, body, url) => {
        if (path === `/v1/projects/${PROJECT_ID}/tickets/owner-candidates`)
          return [
            200,
            url.searchParams.has("after")
              ? { data: [{ user_id: target }], next_cursor: null }
              : { data: [{ user_id: "owner@example.com" }], next_cursor: "next" },
          ];
        if (path === ticketPath && method === "GET")
          return reloadFails
            ? [503, { error: { code: "unavailable", message: "Reload unavailable" } }]
            : [200, ticket({ owner_id: owner })];
        if (path === ticketPath + "/owner") {
          if (refuse) {
            owner = "changed@example.test";
            return [409, { error: { code: "conflict", message: "Owner changed" } }];
          }
          owner = (body as { owner_id: string }).owner_id;
          return [200, ticket({ owner_id: owner })];
        }
        return undefined;
      },
    });
    renderHome(true);
    let panel = await openTicketCard();
    const details = await within(panel).findByRole("region", { name: "Ticket details" });
    await waitFor(() =>
      expect(within(details).getByRole("button", { name: "Ticket owner" })).toHaveTextContent(
        "Owner (you)",
      ),
    );
    const requester = within(details).getByText("Requested by").nextElementSibling;
    expect(requester).toHaveTextContent("you");
    expect(requester?.querySelector('[data-testid="factory-avatar"]')).not.toBeNull();
    fireEvent.click(await within(panel).findByRole("button", { name: "Edit description" }));
    let description = within(panel).getByRole("textbox", { name: "Description" });
    let comment = within(panel).getByRole("textbox", { name: "Comment" });
    fireEvent.change(description, { target: { value: "Keep my description draft" } });
    fireEvent.change(comment, { target: { value: "Keep my comment" } });
    expect(recorded.some((r) => r.path.includes("owner-candidates"))).toBe(false);
    fireEvent.click(within(panel).getByRole("button", { name: "Ticket owner" }));
    let chooser = await screen.findByRole("dialog", { name: "Choose ticket owner" });
    fireEvent.click(await within(chooser).findByRole("button", { name: "More people" }));
    // Rows show one line per person; the email moves to a tooltip on keyboard focus and hover.
    const nextRow = await within(chooser).findByRole("button", { name: "Next next@example.test" });
    expect(within(nextRow).queryByText(target)).toBeNull();
    expect(within(nextRow).getByText("Next")).toBeInTheDocument();
    fireEvent.focus(nextRow);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(target);
    // Above the row and wrapping, so the email isn't cut off at the screen edge on a phone.
    const emailTip = document.querySelector('[data-slot="tooltip-content"]');
    expect(emailTip).toHaveAttribute("data-side", "top");
    expect(emailTip).toHaveClass("break-all");
    fireEvent.blur(nextRow);
    // The disabled current owner's email must stay reachable by Tab and hover, without activating it.
    const keys = userEvent.setup();
    nextRow.focus();
    await keys.tab({ shift: true });
    const currentRow = within(chooser).getByRole("group", {
      name: "Owner (you) owner@example.com",
    });
    expect(currentRow).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent("owner@example.com");
    const ownerWrites = () => recorded.filter((r) => r.path === ticketPath + "/owner").length;
    await keys.keyboard("{Enter} ");
    expect(ownerWrites()).toBe(0);
    currentRow.blur();
    await keys.hover(currentRow);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("owner@example.com");
    await keys.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    expect(screen.getByRole("dialog", { name: "Choose ticket owner" })).toBeInTheDocument();
    fireEvent.click(nextRow);
    expect(await within(chooser).findByRole("alert")).toHaveTextContent("Owner changed");
    reloadFails = true;
    fireEvent.click(within(chooser).getByRole("button", { name: "Reload ticket" }));
    expect(await within(chooser).findByText("Reload unavailable")).toBeInTheDocument();
    expect(within(chooser).getByRole("button", { name: "Next next@example.test" })).toBeDisabled();
    fireEvent.keyDown(chooser, { key: "Escape" });
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "Choose ticket owner" })).toBeNull(),
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Ticket owner" }));
    chooser = await screen.findByRole("dialog", { name: "Choose ticket owner" });
    expect(within(chooser).getByText("Reload unavailable")).toBeInTheDocument();
    expect(within(chooser).getByRole("button", { name: "Next next@example.test" })).toBeDisabled();
    expect(description).toHaveValue("Keep my description draft");
    expect(comment).toHaveValue("Keep my comment");
    fireEvent.keyDown(chooser, { key: "Escape" });
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "Choose ticket owner" })).toBeNull(),
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
    await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
    panel = await openTicketCard();
    description = within(panel).getByRole("textbox", { name: "Description" });
    comment = within(panel).getByRole("textbox", { name: "Comment" });
    fireEvent.click(within(panel).getByRole("button", { name: "Ticket owner" }));
    chooser = await screen.findByRole("dialog", { name: "Choose ticket owner" });
    expect(within(chooser).getByRole("button", { name: "Next next@example.test" })).toBeDisabled();
    expect(recorded.filter((r) => r.path === ticketPath + "/owner")).toHaveLength(1);
    reloadFails = false;
    fireEvent.click(within(chooser).getByRole("button", { name: "Reload ticket" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog", { name: "Choose ticket owner" })).toBeNull(),
    );
    refuse = false;
    fireEvent.click(within(panel).getByRole("button", { name: "Ticket owner" }));
    chooser = await screen.findByRole("dialog", { name: "Choose ticket owner" });
    fireEvent.click(await within(chooser).findByRole("button", { name: "Next next@example.test" }));
    await waitFor(() =>
      expect(within(panel).getByRole("button", { name: "Ticket owner" })).toHaveTextContent("Next"),
    );
    expect(description).toHaveValue("Keep my description draft");
    expect(comment).toHaveValue("Keep my comment");
    expect(recorded.filter((r) => r.path === ticketPath + "/owner").map((r) => r.body)).toEqual([
      { owner_id: target, expected_owner_id: "owner@example.com" },
      { owner_id: target, expected_owner_id: "changed@example.test" },
    ]);
    expect(recorded.some((r) => r.method !== "GET" && r.path.includes("/shares"))).toBe(false);
  });
  it.each([
    [LEVEL_READ, true, true],
    [LEVEL_EDIT, true, true],
    [LEVEL_MANAGE, false, true],
    [LEVEL_MANAGE, true, false],
    [LEVEL_MANAGE, true, undefined],
  ] as const)(
    "leaves ownership read-only without support, rollout or Manager access (%s, %s, %s)",
    async (level, supported, rollout) => {
      const recorded = serve({
        owned: false,
        level,
        extraSettings: () => ({ ticket_owner_handoffs: rollout }),
        override: (method, path) =>
          method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`
            ? [200, ticket({ ...(supported ? { owner_id: "responsible@example.test" } : {}) })]
            : undefined,
      });
      renderHome(true);
      const panel = await openTicketCard();
      expect(
        await within(panel).findByText(supported ? "Responsible" : "Unavailable on this server"),
      ).toBeInTheDocument();
      expect(within(panel).queryByRole("button", { name: "Ticket owner" })).toBeNull();
      expect(recorded.some((r) => r.path.includes("owner-candidates"))).toBe(false);
    },
  );
});

// Ticket details show no cost line and opening a ticket makes no attribution read.
describe("Factory ticket details without cost", () => {
  it("renders no ticket cost and sends no attribution request", async () => {
    const recorded = serve({ owned: false, level: LEVEL_READ, betaAvailable: true });
    renderHome(true);
    const panel = await openTicketCard();
    await waitFor(() =>
      expect(recorded.some((r) => r.path === `/v1/projects/${PROJECT_ID}/factory`)).toBe(true),
    );
    expect(within(panel).queryByText(/Ticket cost/)).toBeNull();
    expect(recorded.filter((r) => r.path.includes("/spend/attribution/"))).toEqual([]);
  });
});

describe("Factory project spend", () => {
  const spendPath = `/v1/projects/${PROJECT_ID}/factory/beta/spend`;
  const spend: FactorySpend = {
    unit: "micro_usd",
    first_day: 20000,
    last_day: 20006,
    by_day: Array.from({ length: 7 }, (_, index) => ({
      day: 20000 + index,
      micros: index === 6 ? 2_345_670 : 0,
    })),
    total_micros: 2_345_670,
    approximate: true,
    approximation_reasons: ["lossy_collection", "unreadable_totals"],
  };

  it.each(
    [false, undefined].flatMap((betaAvailable) =>
      ["summary&section=spend", "rules&rules_section=tools"].map((view) => ({
        betaAvailable,
        view,
      })),
    ),
  )(
    "does not request or display spend when beta availability is $betaAvailable at $view",
    async ({ betaAvailable, view }) => {
      // Direct Summary and Rules links must not bypass beta gating.
      const recorded = serve({ owned: true, level: LEVEL_MANAGE, betaAvailable });
      renderHome(true, `/projects/Payments?tab=${view}`, { title: true });
      expect(await screen.findByTestId("factory-ticket-board")).toBeVisible();
      expect(recorded.some(({ path }) => path.includes("/factory/beta/"))).toBe(false);
      expect(screen.queryByText(/spend/i, { ignore: '[data-testid="location"]' })).toBeNull();
      expect(recorded.some(({ path }) => path.includes("/telemetry"))).toBe(false);
      expect(screen.queryByRole("button", { name: "Insights · Beta" })).toBeNull();
      expect(screen.queryByRole("button", { name: "PR metrics · Beta" })).toBeNull();
      expect(screen.queryByRole("link", { name: "Summary" })).toBeNull();
      expect(screen.queryByRole("link", { name: "Config" })).toBeNull();
      expect(screen.queryByRole("navigation", { name: "Config sections" })).toBeNull();
    },
  );

  it("shows approximate daily USD totals to shared Viewers and removes them when beta closes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      betaAvailable: true,
      override: (_method, path) => (path === spendPath ? [200, spend] : undefined),
    });
    const client = renderHome(false, undefined, { factoryAvailable: true, title: true });
    fireEvent.click(await screen.findByRole("button", { name: "Total spend: $2.35 · 7 days" }));
    const details = await screen.findByRole("dialog", { name: "Project spend" });
    expect(within(details).getByRole("table")).toHaveTextContent("Day (UTC)");
    expect(within(details).getByRole("heading")).toHaveTextContent("Project spend · last 7 days");
    expect(within(details).getAllByRole("row")).toHaveLength(8);
    expect(within(details).getByRole("row", { name: "2024-10-04 $0.00" })).toBeInTheDocument();
    expect(within(details).getByRole("row", { name: "2024-10-10 $2.35" })).toBeInTheDocument();
    expect(within(details).queryByText("No spend recorded in this window.")).toBeNull();
    expect(details).toHaveTextContent("some usage may not have been collected");
    expect(details).toHaveTextContent("Some recorded totals could not be read and are excluded.");
    expect(
      recorded.filter(({ path }) => path.startsWith(spendPath)).map(({ path }) => path),
    ).toEqual([`${spendPath}?days=7`]);
    await act(async () => {
      client.setQueryData<FactorySettings>(
        factoryKeys.settings(PROJECT_ID),
        (data) => data && { ...data, beta_available: false },
      );
    });
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Project spend" })).toBeNull());
    expect(screen.queryByRole("button", { name: /Total spend/ })).toBeNull();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(recorded.filter(({ path }) => path.startsWith(spendPath))).toHaveLength(1);
  });

  it.each([false, true])(
    "distinguishes an empty window from unreadable totals (unreadable %s)",
    async (unreadable) => {
      serve({
        owned: true,
        level: LEVEL_READ,
        betaAvailable: true,
        override: (_method, path) =>
          path === spendPath
            ? [
                200,
                {
                  ...spend,
                  total_micros: 0,
                  by_day: spend.by_day.map(({ day }) => ({
                    day,
                    micros: 0,
                  })),
                  approximation_reasons: unreadable
                    ? ["lossy_collection", "unreadable_totals"]
                    : ["lossy_collection"],
                },
              ]
            : undefined,
      });
      renderHome(true, undefined, { title: true });
      fireEvent.click(await screen.findByRole("button", { name: "Total spend: $0.00 · 7 days" }));
      const details = await screen.findByRole("dialog", { name: "Project spend" });
      expect(within(details).queryByText("No spend recorded in this window.") !== null).toBe(
        !unreadable,
      );
      expect(details.textContent?.includes("could not be read")).toBe(unreadable);
    },
  );

  it.each([401, 403, 404, 500])(
    "hides cached totals after a %s and offers retry only for a service error",
    async (status) => {
      let failed = false;
      serve({
        owned: true,
        level: LEVEL_MANAGE,
        betaAvailable: true,
        override: (_method, path) =>
          path === spendPath
            ? failed
              ? [status, { error: { code: "unavailable", message: "Unavailable" } }]
              : [200, spend]
            : undefined,
      });
      const client = renderHome(true, undefined, { title: true });
      await screen.findByRole("button", { name: /Total spend/ });
      failed = true;
      await act(async () => {
        await client.invalidateQueries({ queryKey: factoryKeys.spend(PROJECT_ID, 7) });
      });
      await waitFor(() => expect(screen.queryByRole("button", { name: /Total spend/ })).toBeNull());
      expect(screen.queryByRole("button", { name: "Retry spend" }) !== null).toBe(status === 500);
      if (status === 500) {
        expect(screen.getByText("Spend unavailable")).toHaveAttribute("role", "status");
      }
    },
  );

  it("refreshes once a minute, stops after errors, resumes on retry and stops after leaving", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let failed = false;
    const recorded = serve({
      owned: true,
      level: LEVEL_READ,
      betaAvailable: true,
      override: (_method, path) =>
        path === spendPath
          ? failed
            ? [500, { error: { code: "unavailable", message: "Unavailable" } }]
            : [200, spend]
          : undefined,
    });
    renderHome(true, undefined, { title: true });
    await screen.findByRole("button", { name: /Total spend/ });
    const reads = () => recorded.filter(({ path }) => path.startsWith(spendPath)).length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(59_000);
    });
    expect(reads()).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(reads()).toBe(2);
    failed = true;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    await screen.findByText("Spend unavailable");
    expect(reads()).toBe(3);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(reads()).toBe(3);
    failed = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry spend" }));
    await screen.findByRole("button", { name: /Total spend/ });
    expect(reads()).toBe(4);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(reads()).toBe(5);
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    await screen.findByText("Elsewhere");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(120_000);
    });
    expect(reads()).toBe(5);
  });
});

describe("Factory project navigation", () => {
  const reply = (_method: string, path: string): Reply | undefined => {
    if (path === `/v1/projects/${PROJECT_ID}/tickets/search`)
      return [
        200,
        { data: [{ ...ticket(), match: { field: "title", snippet: "" } }], next_cursor: null },
      ];
    return undefined;
  };

  function serveNavigation(beta: boolean | undefined, level = LEVEL_EDIT) {
    return serve({
      owned: false,
      level,
      betaAvailable: beta,
      override: (method, path) => {
        const projectPath = `/v1/projects/${PROJECT_ID}`;
        if (method === "GET" && path === `${projectPath}/factory/shares`)
          return [200, { object: "list", data: [], next_cursor: null }];
        if (method === "GET" && path === `${projectPath}/factory/mandate-proposals`)
          return [200, { items: [], next_cursor: null }];
        if (method === "GET" && path === `${projectPath}/factory/session-defaults`)
          return [
            200,
            {
              host_type: null,
              host_id: null,
              host_name: null,
              workspace: null,
              use_worktree: null,
              base_branch: null,
              agent_id: null,
              agent_name: null,
              model: "saved-model",
              effort: "medium",
              can_edit: ["model", "effort"],
              unavailable: {},
            },
          ];
        const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
        if (method === "GET" && path === ticketPath)
          return [200, ticket({ related_ids: [NEW_TICKET_ID] })];
        if (path === `${ticketPath}/related`)
          return [
            200,
            {
              data: [ticket({ id: NEW_TICKET_ID, number: 418, title: "Related synthetic ticket" })],
              next_cursor: null,
            },
          ];
        return path === `/v1/projects/${PROJECT_ID}/factory/beta/spend`
          ? [404, { detail: "Not found" }]
          : (serveLead(method, path) ?? reply(method, path));
      },
    });
  }

  it("falls back to Board for an old Summary link", async () => {
    const recorded = serveNavigation(true);
    renderHome(true, "/projects/Payments?tab=summary&section=prs&folder=notes");
    const views = within(await screen.findByRole("navigation", { name: "Project views" }));
    expect(views.getAllByRole("link").map((link) => link.textContent)).toEqual(["Board", "Config"]);
    expect(views.getByRole("link", { name: "Board" })).toHaveAttribute("aria-current", "page");
    expect(screen.queryByRole("link", { name: "Summary" })).toBeNull();
    expect(await screen.findByTestId("factory-ticket-board")).toBeVisible();
    expect(await screen.findByRole("button", { name: "Lead chat" })).toBeVisible();
    await waitFor(() => {
      const boardLocation = new URL(
        screen.getByTestId("location").textContent!,
        "https://example.test",
      );
      expect(Object.fromEntries(boardLocation.searchParams)).toEqual({ folder: "notes" });
    });
    expect(
      recorded.some(({ path }) =>
        /\/(telemetry|merged-prs|line-stats|attribution)(?:\?|$)/.test(path),
      ),
    ).toBe(false);
    fireEvent.change(screen.getByRole("searchbox", { name: "Search tickets" }), {
      target: { value: "login redirect" },
    });
    const results = await screen.findByRole("region", { name: "Ticket search results" });
    expect(
      await within(results).findByRole("link", { name: /Fix the login redirect/ }),
    ).toBeVisible();
    const location = new URL(screen.getByTestId("location").textContent!, "https://example.test");
    expect(Object.fromEntries(location.searchParams)).toEqual({ folder: "notes" });
  });

  // Guards read-only memory browsing and paging; missed because Rules journeys never read memory.
  const readerMemoryBase = `/v1/projects/${PROJECT_ID}/memory`;
  const literalText = "Remember <b>literal markup</b>.";

  function serveReaderMemory({ delayEntry = false } = {}) {
    let failEntry = delayEntry;
    let failNextPage = true;
    let finishEntry: ((reply: Reply) => void) | undefined;
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      betaAvailable: true,
      override: (_method, path, _body, url) => {
        if (path === `${readerMemoryBase}/entry`) {
          if (failEntry) {
            failEntry = false;
            return new Promise<Reply>((resolve) => {
              finishEntry = resolve;
            });
          }
          return [200, { path: url.searchParams.get("path"), text: literalText }];
        }
        if (path !== `${readerMemoryBase}/entries`) return undefined;
        if (url.searchParams.has("page_token") && failNextPage) {
          failNextPage = false;
          return [503, { detail: "Memory page temporarily unavailable" }];
        }
        return [
          200,
          {
            entries: (url.searchParams.has("page_token")
              ? ["/project/later"]
              : ["/project/notes", "/identities/reviewer/checkpoint"]
            ).map((entryPath) => ({ path: entryPath, snippet: "Saved note" })),
            next_page_token: url.searchParams.has("page_token") ? null : "next-page",
          },
        ];
      },
    });
    renderHome(true);
    const listReads = () =>
      recorded.filter(({ path }) => path.startsWith(`${readerMemoryBase}/entries?`));
    return {
      recorded,
      listReads,
      get finishEntry() {
        return finishEntry;
      },
    };
  }

  it("opens Memory for a reader and retries a failed entry as literal text", async () => {
    const reader = serveReaderMemory({ delayEntry: true });
    const { recorded, listReads } = reader;
    const views = within(await screen.findByRole("navigation", { name: "Project views" }));
    const memory = screen.getByRole("tab", { name: "Memory" });
    expect(views.getAllByRole("link").map((link) => link.textContent)).toEqual(["Board", "Config"]);
    expect(recorded.some(({ path }) => path.startsWith(readerMemoryBase))).toBe(false);
    fireEvent.click(memory);
    expect(screen.getByTestId("location")).toHaveTextContent("tool=memory");
    expect(memory).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("heading", { name: "Memory" })).toHaveFocus();
    fireEvent.click(await screen.findByRole("button", { name: "project" }));
    expect(screen.getByRole("button", { name: "identities" })).toBeVisible();
    const notes = screen.getByRole("button", { name: "notes" });
    fireEvent.click(notes);
    expect(screen.getByRole("heading", { name: "/project/notes" })).toHaveFocus();
    await screen.findByText("Loading memory...");
    await waitFor(() => expect(reader.finishEntry).toBeTypeOf("function"));
    await act(async () => reader.finishEntry!([503, { detail: "Memory temporarily unavailable" }]));
    fireEvent.click(await screen.findByRole("button", { name: "Retry loading memory" }));
    const text = await screen.findByText(literalText);
    expect(text.tagName).toBe("PRE");
    expect(text.querySelector("b")).toBeNull();
    expect(recorded.find(({ path }) => path.startsWith(`${readerMemoryBase}/entry?`))?.path).toBe(
      `${readerMemoryBase}/entry?path=%2Fproject%2Fnotes`,
    );
    expect(listReads().map(({ path }) => path)).toEqual([
      `${readerMemoryBase}/entries?path_prefix=%2F&page_size=50`,
      `${readerMemoryBase}/entries?path_prefix=%2Fproject&page_size=50`,
    ]);
    fireEvent.click(notes);
    expect(notes).toHaveAttribute("aria-pressed", "false");
    expect(screen.queryByText(literalText)).toBeNull();
    expect(screen.queryByRole("button", { name: "Delete selected memories" })).toBeNull();
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
    expect(
      recorded.filter(({ method, path }) => path.startsWith(readerMemoryBase) && method !== "GET"),
    ).toEqual([]);
  });

  it("pages a reader's Memory list through failures and retry", async () => {
    const { recorded, listReads } = serveReaderMemory();
    fireEvent.click(await screen.findByRole("tab", { name: "Memory" }));
    await screen.findByRole("button", { name: "identities" });
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    const retry = await screen.findByRole("button", { name: "Retry loading memories" });
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load memories.");
    fireEvent.click(retry);
    fireEvent.click(await screen.findByRole("button", { name: "project" }));
    expect(screen.queryByRole("button", { name: "identities" })).toBeNull();
    expect(screen.getByRole("button", { name: "later" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
    expect(await screen.findByRole("button", { name: "identities" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "later" })).toBeNull();
    expect(
      listReads()
        .slice(0, 3)
        .map(({ path }) => path),
    ).toEqual([
      `${readerMemoryBase}/entries?path_prefix=%2F&page_size=50`,
      `${readerMemoryBase}/entries?path_prefix=%2F&page_size=50&page_token=next-page`,
      `${readerMemoryBase}/entries?path_prefix=%2F&page_size=50&page_token=next-page`,
    ]);
    expect(
      recorded.filter(({ method, path }) => path.startsWith(readerMemoryBase) && method !== "GET"),
    ).toEqual([]);
  });

  it("returns focus to the rail on Close and Escape, and reopens a reader's Memory entry", async () => {
    const { recorded } = serveReaderMemory();
    const views = within(await screen.findByRole("navigation", { name: "Project views" }));
    const memory = screen.getByRole("tab", { name: "Memory" });
    fireEvent.click(memory);
    expect(screen.getByRole("dialog", { name: "Memory" })).toBeVisible();
    expect(screen.getByTestId("factory-ticket-board")).toBeVisible();
    fireEvent.click(await screen.findByRole("button", { name: "project" }));
    act(() => screen.getByRole("button", { name: "notes" }).focus());
    await userEvent.setup().keyboard("{Enter}");
    expect(await screen.findByText(literalText)).toBeVisible();
    expect(screen.getByRole("heading", { name: "/project/notes" })).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(memory).toHaveFocus());
    expect(memory).toHaveAttribute("aria-selected", "false");
    expect(screen.queryByRole("dialog", { name: "Memory" })).toBeNull();
    expect(screen.getByTestId("location").textContent).not.toContain("tool=");
    expect(views.getByRole("link", { name: "Board" })).toHaveAttribute("aria-current", "page");
    fireEvent.click(memory);
    expect(memory).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText(literalText)).toBeVisible();
    fireEvent.keyDown(screen.getByRole("heading", { name: "/project/notes" }), { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Memory" })).toBeNull();
    await waitFor(() => expect(memory).toHaveFocus());
    expect(
      recorded.filter(({ method, path }) => path.startsWith(readerMemoryBase) && method !== "GET"),
    ).toEqual([]);
  });

  it("cancels a stale Memory refresh when Memory closes and restores the selected entry", async () => {
    const memoryBase = `/v1/projects/${PROJECT_ID}/memory`;
    let refreshing = false;
    let finishRefresh: ((reply: Reply) => void) | undefined;
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      betaAvailable: true,
      override: (_method, path) => {
        if (path === `${memoryBase}/entry`)
          return [200, { path: "/project/notes", text: "Cached memory" }];
        if (path !== `${memoryBase}/entries`) return undefined;
        if (refreshing) {
          return new Promise<Reply>((resolve) => {
            finishRefresh = resolve;
          });
        }
        return [
          200,
          { entries: [{ path: "/project/notes", snippet: "Saved note" }], next_page_token: null },
        ];
      },
    });
    const client = renderHome(true, "/projects/Payments?tool=memory");
    const closeMemory = async () => {
      fireEvent.keyDown(screen.getByRole("heading", { name: "/project/notes" }), { key: "Escape" });
      await waitFor(() => expect(screen.getByRole("tab", { name: "Memory" })).toHaveFocus());
    };
    fireEvent.click(await screen.findByRole("button", { name: "project" }));
    fireEvent.click(screen.getByRole("button", { name: "notes" }));
    expect(await screen.findByText("Cached memory")).toBeVisible();
    await closeMemory();
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.memory(PROJECT_ID), refetchType: "none" }),
    );
    refreshing = true;
    fireEvent.click(screen.getByRole("tab", { name: "Memory" }));
    await waitFor(() => expect(finishRefresh).toBeDefined());
    const refreshSignal = vi
      .mocked(fetch)
      .mock.calls.filter(([input]) => String(input).startsWith(`${memoryBase}/entries?`))
      .at(-1)?.[1]?.signal;
    await closeMemory();
    await waitFor(() => expect(refreshSignal?.aborted).toBe(true));
    await act(async () => finishRefresh!([200, { entries: [], next_page_token: null }]));
    refreshing = false;
    fireEvent.click(screen.getByRole("tab", { name: "Memory" }));
    expect(await screen.findByText("Cached memory")).toBeVisible();
    // The root list on each open, the folder once, and the refresh that was cancelled.
    expect(recorded.filter(({ path }) => path.startsWith(`${memoryBase}/entries?`))).toHaveLength(
      4,
    );
  });

  it("opens Memory as a dialog from a phone's project menu and closes with Escape", async () => {
    viewport.phone = true;
    mockProjectFolderMenu();
    serve({
      owned: false,
      level: LEVEL_READ,
      betaAvailable: true,
      override: (_method, path) =>
        path.endsWith("/memory/entries")
          ? [200, { entries: [], next_page_token: null }]
          : undefined,
    });
    renderHome(true, undefined, { factoryAvailable: true });
    await screen.findByTestId("factory-ticket-board");
    openProjectMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Memory" }));
    const dialog = await screen.findByRole("dialog", { name: "Memory" });
    const heading = within(dialog).getByRole("heading", { name: "Memory" });
    await waitFor(() => expect(heading).toHaveFocus());
    expect(await within(dialog).findByText("No memories on this page.")).toBeVisible();
    expect(screen.getByTestId("factory-ticket-board")).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("tool=memory");
    fireEvent.keyDown(heading, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Memory" })).toBeNull();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Project actions for Payments" })).toHaveFocus(),
    );
  });

  it.each(["tool=memory"])("keeps Memory unavailable without beta support: %s", async (search) => {
    const recorded = serve({ owned: false, level: LEVEL_READ, betaAvailable: false });
    renderHome(true, `/projects/Payments?${search}`);
    await screen.findByTestId("factory-ticket-board");
    expect(screen.queryByRole("tab", { name: "Memory" })).toBeNull();
    expect(screen.queryByRole("link", { name: "Memory" })).toBeNull();
    expect(screen.queryByRole("tabpanel", { name: "Memory" })).toBeNull();
    expect(recorded.some(({ path }) => path.includes("/memory/"))).toBe(false);
  });

  it("counts waiting mandate proposals on Rules and the phone header for a Manager", async () => {
    viewport.phone = true;
    const roster = serveRoster();
    serve({
      owned: true,
      level: LEVEL_MANAGE,
      betaAvailable: true,
      override: (method, path) =>
        method === "GET" && path === `/v1/projects/${PROJECT_ID}/factory/mandate-proposals`
          ? [
              200,
              {
                items: [{ id: "p1", text: "Ship daily.", source_session_id: null, updated_at: 1 }],
                next_cursor: null,
              },
            ]
          : roster(method, path),
    });
    renderHome(true, "/projects/Payments?tab=rules&rules_section=mandate", {
      factoryAvailable: true,
      title: true,
    });
    const content = await screen.findByTestId("factory-rules-content");
    const edit = await within(content).findByRole("button", {
      name: "Edit mandate, 1 proposal waiting",
    });
    expect(within(edit).getByTestId("attention-count")).toHaveTextContent("1");
    const mandateButton = await screen.findByRole("button", {
      name: "Mandate, 1 proposal waiting",
    });
    expect(mandateButton.querySelector("svg")?.parentElement).toHaveClass(
      "size-8",
      "rounded-full",
      "bg-primary/15",
      "text-primary",
      "group-hover/button:bg-primary/20",
      "group-active/button:bg-primary/20",
    );
  });

  it("keeps the ticket draft and related link through Rules and side chat navigation", async () => {
    const recorded = serveNavigation(true);
    renderHome(true, `/projects/Payments?tab=board&ticket=${TICKET_ID}`, {
      factoryAvailable: true,
      sideChat: true,
    });
    const views = within(await screen.findByRole("navigation", { name: "Project views" }));
    const projectViews = () => views;
    const panel = await screen.findByTestId("factory-ticket-panel");
    const draft = await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.change(draft, { target: { value: "Keep this Rules navigation draft" } });
    expect(document.title).toBe("Payments · Board");
    const beforeRules = recorded.length;
    fireEvent.click(projectViews().getByRole("link", { name: "Config" }));
    const rules = () => within(screen.getByTestId("factory-rules-content").parentElement!);
    const sections = within(rules().getByRole("navigation", { name: "Config sections" }));
    const rulesSections = () => sections;
    expect(rules().getByRole("heading", { name: "Config" })).toBeVisible();
    expect(document.title).toBe("Payments · Config");
    expect(screen.getByTestId("factory-ticket-panel")).toBe(panel);
    expect(draft).toHaveValue("Keep this Rules navigation draft");
    expect(recorded.slice(beforeRules).filter(({ path }) => path.includes("/settings"))).toEqual(
      [],
    );

    expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);
    fireEvent.click(rulesSections().getByRole("link", { name: "Advanced" }));
    expect(screen.getByTestId("location")).toHaveTextContent("rules_section=advanced");
    const related = await within(panel).findByRole("link", {
      name: /T-418.*Related synthetic ticket.*Open/,
    });
    expect(
      Object.fromEntries(
        new URL(related.getAttribute("href")!, "https://example.test").searchParams,
      ),
    ).toMatchObject({ tab: "rules", rules_section: "advanced", ticket: NEW_TICKET_ID });
    fireEvent.click(screen.getByRole("link", { name: "Open ticket side chat" }));
    expect(await screen.findByTestId("project-session-panel")).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("rules_section=advanced");
    expect(projectViews().getByRole("link", { name: "Config" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    fireEvent.click(
      within(screen.getByTestId("project-session-panel")).getByRole("button", {
        name: "Close panel",
      }),
    );
    expect(draft).toHaveValue("Keep this Rules navigation draft");
    expect(within(panel).getByRole("textbox", { name: "Comment" })).toBe(draft);
    // Close replaces the chat entry; Back first reaches the preceding Advanced entry.
    const historyControls = () => within(screen.getByTestId("history-controls"));
    fireEvent.click(historyControls().getByRole("button", { name: "Back once" }));
    await waitFor(() =>
      expect(rulesSections().getByRole("link", { name: "Advanced" })).toHaveAttribute(
        "aria-current",
        "page",
      ),
    );
    fireEvent.click(historyControls().getByRole("button", { name: "Back once" }));
    await waitFor(() =>
      expect(rulesSections().getByRole("link", { name: "Mandate" })).toHaveAttribute(
        "aria-current",
        "page",
      ),
    );
  });

  it("keeps the chat draft across Board, Config and history navigation", async () => {
    serveNavigation(true);
    renderHome(true, `/projects/Payments?tab=rules&ticket=${TICKET_ID}`, {
      factoryAvailable: true,
      sideChat: true,
    });
    const panel = await screen.findByTestId("factory-ticket-panel");
    const draft = await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.change(draft, { target: { value: "Keep this Rules navigation draft" } });
    const projectViews = within(screen.getByRole("navigation", { name: "Project views" }));
    fireEvent.click(await screen.findByRole("link", { name: "Open ticket side chat" }));
    await screen.findByTestId("project-session-panel");
    // Guards the user-visible draft-retention promise across both views.
    const chatDraft = within(screen.getByTestId("project-session-panel")).getByRole("textbox", {
      name: "Message",
    });
    fireEvent.change(chatDraft, { target: { value: "Keep my unsent chat message" } });
    for (const name of ["Board", "Config"])
      fireEvent.click(projectViews.getByRole("link", { name }));
    expect(
      within(screen.getByTestId("project-session-panel")).getByRole("textbox", { name: "Message" }),
    ).toBe(chatDraft);
    expect(chatDraft).toHaveValue("Keep my unsent chat message");
    for (let step = 0; step < 2; step++)
      fireEvent.click(
        within(screen.getByTestId("history-controls")).getByRole("button", {
          name: "Back once",
        }),
      );
    expect(
      within(screen.getByTestId("project-session-panel")).getByRole("textbox", { name: "Message" }),
    ).toBe(chatDraft);
    expect(chatDraft).toHaveValue("Keep my unsent chat message");
    fireEvent.click(
      within(screen.getByTestId("project-session-panel")).getByRole("button", {
        name: "Close panel",
      }),
    );
    expect(draft).toHaveValue("Keep this Rules navigation draft");
    expect(within(panel).getByRole("textbox", { name: "Comment" })).toBe(draft);
  });

  it("keeps Board and Config scroll through navigation", async () => {
    serveNavigation(true);
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`, {
      factoryAvailable: true,
    });
    const views = within(await screen.findByRole("navigation", { name: "Project views" }));
    const projectViews = () => views;
    const board = screen.getByTestId("factory-ticket-board");
    board.scrollLeft = 120;
    const lane = screen.getByTestId("factory-lane-open").lastElementChild!;
    lane.scrollTop = 160;
    fireEvent.pointerDown(lane);
    fireEvent.scroll(lane);
    const panel = await screen.findByTestId("factory-ticket-panel");
    await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.click(projectViews().getByRole("link", { name: "Config" }));
    const rulesScroll = screen.getByTestId("factory-rules-content");
    rulesScroll.scrollTop = 80;
    fireEvent.pointerDown(rulesScroll);
    fireEvent.scroll(rulesScroll);
    const history = within(screen.getByTestId("history-controls"));
    const back = history.getByRole("button", { name: "Back once" });
    const forward = history.getByRole("button", { name: "Forward once" });
    for (const button of [back, forward]) fireEvent.click(button);
    expect(screen.getByTestId("factory-ticket-panel")).toBe(panel);
    fireEvent.click(projectViews().getByRole("link", { name: "Board" }));
    expect(board.scrollLeft).toBe(120);
    expect(lane.scrollTop).toBe(160);
    fireEvent.click(projectViews().getByRole("link", { name: "Config" }));
    expect(rulesScroll.scrollTop).toBe(80);
  });

  it("keeps Rules focus and scroll across ticket and Files navigation", async () => {
    serveNavigation(true, LEVEL_MANAGE);
    renderHome(true, `/projects/Payments?tab=rules&ticket=${TICKET_ID}`, {
      factoryAvailable: true,
    });
    await screen.findByRole("navigation", { name: "Project views" });
    const projectViews = () => within(screen.getByRole("navigation", { name: "Project views" }));
    const panel = await screen.findByTestId("factory-ticket-panel");
    await within(panel).findByRole("textbox", { name: "Comment" });
    const rulesScroll = screen.getByTestId("factory-rules-content");
    const rules = () => within(screen.getByTestId("factory-rules-content").parentElement!);
    rulesScroll.scrollTop = 80;
    fireEvent.pointerDown(rulesScroll);
    fireEvent.scroll(rulesScroll);
    const sections = within(rules().getByRole("navigation", { name: "Config sections" }));
    fireEvent.click(sections.getByRole("link", { name: "Advanced" }));
    expect(sections.getByRole("link", { name: "Advanced" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByRole("button", {
        name: "Back once",
      }),
    );
    await waitFor(() =>
      expect(sections.getByRole("link", { name: "Mandate" })).toHaveAttribute(
        "aria-current",
        "page",
      ),
    );
    fireEvent.click(projectViews().getByRole("link", { name: "Config" }));
    fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
    expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
    expect(projectViews().getByRole("link", { name: "Config" })).toHaveFocus();
    expect(rulesScroll.scrollTop).toBe(80);
    fireEvent.click(screen.getByRole("tab", { name: "Files" }));
    const files = await screen.findByRole("region", { name: "Project files" });
    expect(files).toBeVisible();
    fireEvent.click(within(files).getByRole("button", { name: "Close files" }));
    expect(rules().getByRole("heading", { name: "Config" })).toBeVisible();
    expect(rulesScroll.scrollTop).toBe(80);
  });

  it("keeps Advanced drafts across Team navigation", async () => {
    const recorded = serveNavigation(true, LEVEL_MANAGE);
    const client = renderHome(true, "/projects/Payments?tab=rules&rules_section=advanced", {
      factoryAvailable: true,
    });
    await screen.findByRole("spinbutton", { name: "Helpers per role at once" });
    const rules = () => within(screen.getByTestId("factory-rules-content").parentElement!);
    const sections = within(rules().getByRole("navigation", { name: "Config sections" }));
    const rulesSections = () => sections;
    const helperLimit = rules().getByRole("spinbutton", {
      name: "Helpers per role at once",
    });
    const defaultModel = await rules().findByRole("combobox", { name: "Default model" });
    const defaultEffort = rules().getByRole("combobox", { name: "Default effort" });
    const sessionDefaultReads = () =>
      recorded.filter(
        ({ method, path }) =>
          method === "GET" && path === `/v1/projects/${PROJECT_ID}/factory/session-defaults`,
      );
    const readsWhileAdvancedWasOpen = sessionDefaultReads().length;
    expect(readsWhileAdvancedWasOpen).toBeGreaterThan(0);
    fireEvent.change(helperLimit, { target: { value: "4" } });
    fireEvent.pointerDown(defaultModel, { button: 0, pointerType: "mouse" });
    fireEvent.click(await screen.findByRole("option", { name: "Agent default" }));
    fireEvent.pointerDown(defaultEffort, { button: 0, pointerType: "mouse" });
    fireEvent.click(await screen.findByRole("option", { name: "High" }));
    expect(rules().getByText("Not saved yet.")).toBeVisible();
    fireEvent.click(rulesSections().getByRole("link", { name: "Approvals" }));
    fireEvent.click(
      within(screen.getByRole("navigation", { name: "Config sections" })).getByRole("link", {
        name: "Agent teams",
      }),
    );
    fireEvent.click(
      within(await screen.findByRole("navigation", { name: "Team" })).getByRole("button", {
        name: "Routing",
      }),
    );
    expect(await screen.findByRole("heading", { name: "Agent teams" })).toBeVisible();
    expect(screen.getByRole("heading", { name: "Routing" })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("rules_section=team");
    fireEvent.click(rulesSections().getByRole("link", { name: "Advanced" }));
    await act(async () => {});
    await waitFor(() =>
      expect(client.getQueryState(["factory", PROJECT_ID, "session-defaults"])?.fetchStatus).toBe(
        "idle",
      ),
    );
    expect(sessionDefaultReads()).toHaveLength(readsWhileAdvancedWasOpen + 1);
    expect(rules().getByRole("spinbutton", { name: "Helpers per role at once" })).toBe(helperLimit);
    expect(helperLimit).toHaveValue(4);
    expect(rules().getByRole("combobox", { name: "Default model" })).toBe(defaultModel);
    expect(defaultModel).toHaveTextContent("Agent default");
    expect(rules().getByRole("combobox", { name: "Default effort" })).toBe(defaultEffort);
    expect(defaultEffort).toHaveTextContent("High");
    expect(rules().getByText("Not saved yet.")).toBeVisible();
  });

  it("keeps unsaved Advanced settings through Rules sections and hidden invalidation", async () => {
    const recorded = serveNavigation(true, LEVEL_MANAGE);
    const client = renderHome(true, "/projects/Payments?tab=rules&rules_section=advanced", {
      factoryAvailable: true,
    });
    await screen.findByRole("spinbutton", { name: "Helpers per role at once" });
    const rules = () => within(screen.getByTestId("factory-rules-content").parentElement!);
    const sections = within(rules().getByRole("navigation", { name: "Config sections" }));
    const rulesSections = () => sections;
    const defaultModel = await rules().findByRole("combobox", { name: "Default model" });
    const defaultEffort = rules().getByRole("combobox", { name: "Default effort" });
    fireEvent.pointerDown(defaultModel, { button: 0, pointerType: "mouse" });
    fireEvent.click(await screen.findByRole("option", { name: "Agent default" }));
    fireEvent.pointerDown(defaultEffort, { button: 0, pointerType: "mouse" });
    fireEvent.click(await screen.findByRole("option", { name: "High" }));
    const sessionDefaultReads = () =>
      recorded.filter(
        ({ method, path }) =>
          method === "GET" && path === `/v1/projects/${PROJECT_ID}/factory/session-defaults`,
      );
    fireEvent.click(rulesSections().getByRole("link", { name: "Approvals" }));
    expect(screen.queryByRole("button", { name: "Team" })).toBeNull();
    expect(screen.queryByText("Edit team and routing")).toBeNull();
    expect(screen.queryByText(/^Router:/)).toBeNull();
    fireEvent.click(rulesSections().getByRole("link", { name: "Agent teams" }));
    expect(await screen.findByRole("heading", { name: "Agent teams" })).toBeVisible();
    const readsBeforeHiddenInvalidation = sessionDefaultReads().length;
    await act(() =>
      client.invalidateQueries({
        queryKey: ["factory", PROJECT_ID, "session-defaults"],
        exact: true,
      }),
    );
    expect(sessionDefaultReads()).toHaveLength(readsBeforeHiddenInvalidation);
    fireEvent.click(rulesSections().getByRole("link", { name: "Advanced" }));
    await waitFor(() =>
      expect(sessionDefaultReads()).toHaveLength(readsBeforeHiddenInvalidation + 1),
    );
    await waitFor(() =>
      expect(client.getQueryState(["factory", PROJECT_ID, "session-defaults"])?.fetchStatus).toBe(
        "idle",
      ),
    );
    expect(rules().getByRole("combobox", { name: "Default model" })).toBe(defaultModel);
    expect(defaultModel).toHaveTextContent("Agent default");
    expect(rules().getByRole("combobox", { name: "Default effort" })).toBe(defaultEffort);
    expect(defaultEffort).toHaveTextContent("High");
  });

  it("keeps the phone lane scroll while Config hides the mounted board", async () => {
    viewport.phone = true;
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {},
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    try {
      serve({ owned: true, level: LEVEL_READ, betaAvailable: true, override: reply });
      renderHome(true, undefined, { factoryAvailable: true });
      const board = await screen.findByTestId("factory-ticket-board");
      await within(board).findByRole("link", { name: /Fix the login redirect/ });
      const laneScroller = screen.getByTestId("factory-lane-open").lastElementChild!;
      fireEvent.pointerDown(laneScroller);
      laneScroller.scrollTop = 148;
      fireEvent.scroll(laneScroller);

      fireEvent.click(screen.getByRole("link", { name: "Config" }));
      await screen.findByTestId("factory-rules-content");
      expect(screen.getByTestId("factory-ticket-board")).toBe(board);
      laneScroller.scrollTop = 0;
      fireEvent.scroll(laneScroller);

      fireEvent.click(screen.getByRole("link", { name: "Board" }));
      expect(screen.getByTestId("factory-ticket-board")).toBe(board);
      expect(screen.getByTestId("factory-lane-open").lastElementChild).toBe(laneScroller);
      expect(laneScroller.scrollTop).toBe(148);
    } finally {
      viewport.phone = false;
    }
  });
});

describe("Factory ticket board levels", () => {
  it("hides cached details after a denied refetch without a live socket", async () => {
    let denied = false;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) =>
        denied && method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`
          ? [403, { error: { code: "forbidden", message: "Access denied" } }]
          : undefined,
    });
    const client = renderHome(true);
    const panel = await openTicketCard();
    await within(panel).findByText("Seen on staging too.");
    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    fireEvent.change(within(panel).getByRole("textbox", { name: "Title" }), {
      target: { value: "Pending title draft" },
    });
    denied = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) });
    });
    expect(await within(panel).findByRole("alert")).toHaveTextContent("Couldn’t load this ticket.");
    expect(within(panel).getByRole("heading", { name: "Ticket" })).toBeInTheDocument();
    expect(within(panel).queryByText("It loops after sign-in.")).toBeNull();
    expect(within(panel).queryByText("Seen on staging too.")).toBeNull();
    expect(within(panel).queryByRole("textbox", { name: "Title" })).toBeNull();
    expect(within(panel).queryByDisplayValue("Pending title draft")).toBeNull();
    denied = false;
    fireEvent.click(within(panel).getByRole("button", { name: "Try again" }));
    await within(panel).findByText("Seen on staging too.");
    // An authoritative read refusal drops the ticket's stored drafts.
    expect(within(panel).queryByRole("textbox", { name: "Title" })).toBeNull();
    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    expect(within(panel).getByRole("textbox", { name: "Title" })).toHaveValue(
      "Fix the login redirect",
    );
  });

  it("hides revoked details and re-subscribes activity only after Try again succeeds", async () => {
    const emitFrame = captureSessionFrames();
    let activity: ((frame: SessionUpdatesFrame) => void) | undefined;
    vi.mocked(watchTicketActivity).mockImplementation((_ticket, listener) => {
      activity = listener;
      return () => {
        activity = undefined;
      };
    });
    let detailReads = 0;
    let finishRetry!: (reply: Reply) => void;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`) {
          detailReads += 1;
          if (detailReads === 2)
            return [403, { error: { code: "forbidden", message: "Access denied" } }];
          if (detailReads === 3)
            return new Promise<Reply>((resolve) => {
              finishRetry = resolve;
            });
        }
        return undefined;
      },
    });
    const client = renderHome(true, "/projects/Payments", { push: true });
    const panel = await openTicketCard();
    await within(panel).findByText("Seen on staging too.");
    const registrations = vi.mocked(watchTicketActivity).mock.calls.length;
    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    fireEvent.change(within(panel).getByRole("textbox", { name: "Title" }), {
      target: { value: "Pending title draft" },
    });
    const removeTicket = () => {
      const frame = {
        type: "ticket_removed" as const,
        project_id: PROJECT_ID,
        ticket_id: TICKET_ID,
      };
      activity?.(frame);
      emitFrame(frame);
    };
    act(removeTicket);
    expect(within(panel).queryByText("It loops after sign-in.")).not.toBeInTheDocument();
    expect(client.getQueryData(factoryKeys.ticket(PROJECT_ID, TICKET_ID))).toBeUndefined();
    expect(activity).toBeUndefined();
    expect(within(panel).queryByRole("textbox", { name: "Title" })).toBeNull();
    expect(within(panel).queryByDisplayValue("Pending title draft")).toBeNull();
    fireEvent.click(within(panel).getByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.ticket(PROJECT_ID, TICKET_ID))?.status).toBe("error"),
    );
    expect(activity).toBeUndefined();
    expect(within(panel).queryByText("Seen on staging too.")).toBeNull();
    fireEvent.click(within(panel).getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(detailReads).toBe(3));
    act(removeTicket);
    await act(async () => {
      finishRetry([200, ticket()]);
    });
    expect(within(panel).getByRole("alert")).toBeInTheDocument();
    expect(client.getQueryData(factoryKeys.ticket(PROJECT_ID, TICKET_ID))).toBeUndefined();
    expect(activity).toBeUndefined();
    expect(within(panel).queryByText("Seen on staging too.")).toBeNull();
    fireEvent.click(within(panel).getByRole("button", { name: "Try again" }));
    await within(panel).findByText("Seen on staging too.");
    expect(activity).toBeDefined();
    expect(vi.mocked(watchTicketActivity).mock.calls.length).toBe(registrations + 1);
    expect(within(panel).queryByDisplayValue("Pending title draft")).toBeNull();
    expect(within(panel).queryByRole("textbox", { name: "Title" })).toBeNull();
    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    expect(within(panel).getByRole("textbox", { name: "Title" })).toHaveValue(
      "Fix the login redirect",
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Edit description" }));
    expect(within(panel).getByRole("textbox", { name: "Description" })).toHaveValue(
      "It loops after sign-in.",
    );
  });

  it("purges a revoked ticket whose first detail read is still pending", async () => {
    const emitFrame = captureSessionFrames();
    let finishDetail!: (reply: Reply) => void;
    let reads = 0;
    serve({
      owned: true,
      level: LEVEL_READ,
      override: (method, path) => {
        if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`) {
          reads += 1;
          return new Promise<Reply>((resolve) => {
            finishDetail = resolve;
          });
        }
        return undefined;
      },
    });
    const client = renderHome(true, "/projects/Payments", { push: true });
    const panel = await openTicketCard();
    await waitFor(() => expect(reads).toBe(1));
    expect(within(panel).getByLabelText("Loading ticket")).toBeInTheDocument();
    act(() => {
      const previousEvent = Object.getOwnPropertyDescriptor(window, "event");
      Object.defineProperty(window, "event", {
        configurable: true,
        writable: true,
        value: new MessageEvent("message"),
      });
      try {
        emitFrame({
          type: "ticket_removed",
          project_id: PROJECT_ID,
          ticket_id: TICKET_ID,
        });
      } finally {
        if (previousEvent) Object.defineProperty(window, "event", previousEvent);
        else Reflect.deleteProperty(window, "event");
      }
    });
    await within(panel).findByRole("alert");
    await act(async () => {
      finishDetail([200, ticket()]);
    });
    expect(client.getQueryData(factoryKeys.ticket(PROJECT_ID, TICKET_ID))).toBeUndefined();
    expect(within(panel).queryByText("It loops after sign-in.")).not.toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
    const reopened = await openTicketCard();
    await waitFor(() => expect(reads).toBe(2));
    expect(within(reopened).getByLabelText("Loading ticket")).toBeInTheDocument();
    expect(within(reopened).queryByText("It loops after sign-in.")).not.toBeInTheDocument();
    await act(async () => {
      finishDetail([200, ticket()]);
    });
    expect(await within(reopened).findByText("It loops after sign-in.")).toBeInTheDocument();
  });

  // An unread ticket with no comments yet still shows its unread mark on the comment slot.
  it.each([1, 0])(
    "shows a Viewer the board and the ticket read-only, and marks what they read (%i comments)",
    async (comments) => {
      const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
      const pullRequest = "https://github.com/example/repo/pull/7";
      const recorded = serve({
        owned: false,
        level: LEVEL_READ,
        override: (method, path, _body, url) => {
          if (
            method === "GET" &&
            path === `/v1/projects/${PROJECT_ID}/tickets` &&
            url.searchParams.get("stage_id") === "open"
          )
            return [200, { object: "list", data: [ticket({ comment_count: comments })] }];
          if (path === ticketPath) return [200, ticket({ comment_count: comments })];
          if (path === `${ticketPath}/pull-requests`)
            return [200, { object: "list", data: [{ url: pullRequest }], next_cursor: null }];
          if (path === `${ticketPath}/pull-requests/status`) {
            const checks = { failing: 0, pending: 0, total: 0, partial: false };
            const closed = { url: pullRequest, state: "CLOSED", is_draft: false, checks };
            return [200, { object: "list", data: [{ ...closed, merge_state_status: null }] }];
          }
          return undefined;
        },
      });
      renderHome(true);
      const unreadCard = await screen.findByRole("link", { name: /Fix the login redirect/ });
      expect(unreadCard).toHaveAccessibleDescription(/Unread/);
      // New activity shows on the comment count, in the highlight color with a dot.
      expect(
        within(unreadCard.parentElement!).getByTestId("factory-card-comments"),
      ).toHaveAttribute("data-unread");
      expect(within(unreadCard.parentElement!).getByTestId("factory-card-comments")).toHaveClass(
        "text-brand-accent",
      );
      if (comments === 0)
        expect(
          within(unreadCard.parentElement!).getByTestId("factory-card-comments"),
        ).toHaveTextContent(/^Unread$/);
      const panel = await openTicketCard();
      expect(await within(panel).findByText("Seen on staging too.")).toBeInTheDocument();
      // A Viewer sees the ticket's pull requests and their live state too.
      const pullRequests = await within(panel).findByRole("region", { name: "Pull requests" });
      expect(await within(pullRequests).findByTestId("pr-status-pills")).toHaveTextContent(
        /^Closed$/,
      );
      expect(within(panel).getByText("It loops after sign-in.")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /New ticket/ })).toBeNull();
      expect(within(panel).queryByRole("textbox", { name: "Comment" })).toBeNull();
      expect(within(panel).queryByRole("combobox", { name: "Stage" })).toBeNull();
      expect(within(panel).queryByRole("button", { name: "Edit description" })).toBeNull();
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
        ).not.toHaveAccessibleDescription(/Unread/),
      );
      const readCard = within(lane).getByRole("link", { name: /Fix the login redirect/ });
      if (comments === 0) {
        expect(within(readCard.parentElement!).queryByTestId("factory-card-comments")).toBeNull();
        return;
      }
      const readComments = within(readCard.parentElement!).getByTestId("factory-card-comments");
      expect(readComments).not.toHaveAttribute("data-unread");
      expect(readComments).not.toHaveClass("text-brand-accent");
    },
  );

  it.each(
    [
      ["image output", "image/png", "chart.png", "output"],
      ["video output", "video/mp4", "clip.mp4", "output"],
      ["text output", "text/plain", "notes.txt", "output"],
      ["Markdown output", "text/markdown", "notes.md", "output"],
      ["PDF output", "application/pdf", "report.pdf", "output"],
      ["binary output", "application/zip", "archive.zip", "output"],
      ["Markdown image", "image/png", "inline.png", "image"],
      ["Markdown video", "video/mp4", "inline.mp4", "image"],
      ["text attachment", "text/markdown", "attached.md", "attachment"],
      ["Markdown image link", "image/png", "linked.png", "link"],
      ["Markdown text link", "text/plain", "linked.txt", "link"],
      ["Markdown untitled text link", "text/plain", "untitled.txt", "untitled-link"],
      ["Markdown PDF link", "application/pdf", "linked.pdf", "link"],
      ["Markdown binary link", "application/zip", "linked.zip", "link"],
      ["Markdown code label", "text/markdown", "docs/report.md", "code-link"],
    ].flatMap(([kind, contentType, filename, source]) =>
      (source.endsWith("link") ? ["click", "Enter"] : ["click"]).map((activation) => [
        source.endsWith("link") ? `${kind} by ${activation}` : kind,
        contentType,
        filename,
        source,
        activation,
      ]),
    ),
  )(
    "opens activity %s in the project viewer",
    async (_kind, contentType, filename, source, activation) => {
      const isLink = source.endsWith("link");
      const basePath = source === "link" ? "/proxy/6767" : "";
      vi.stubGlobal("__OMNIGENT_BASE_PATH__", basePath);
      vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:ticket-image");
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
      const fileId = "2".repeat(32);
      const filePath = `/v1/projects/${PROJECT_ID}/files/${fileId}`;
      const payload = {
        type: "file",
        kind: "artifact",
        file_id: fileId,
        filename,
        content_type: contentType,
      };
      const preview = `![${filename}](${filePath}/content)`;
      const markdownFileLink = `[${filename}](${filePath}/content)`;
      const textBySource: Record<string, string> = {
        image: `${preview} [![linked](${filePath}/content)](https://example.test/report) [**![file link](${filePath}/content)**](${filePath}/content)`,
        attachment: ticketMediaMarkdown(filename, `${filePath}/content`, true),
        link: `[${filename}](${filePath}/content "Project file")`,
        "untitled-link": markdownFileLink,
        "code-link": `[\`${filename}\`](${filePath}/content)`,
        output: markdownFileLink,
      };
      const text = textBySource[source];
      const output =
        source === "output"
          ? { ...events[1], kind: "output", payload }
          : { ...events[1], payload: { text, audience: "human" } };
      const missing = {
        ...events[1],
        kind: "output",
        id: "event-2",
        position: 2,
        payload: {
          ...payload,
          file_id: "3".repeat(32),
          filename: "gone.png",
          content_type: "image/png",
        },
      };
      const recorded = serve({
        owned: true,
        level: LEVEL_READ,
        override: (_, path) => {
          if (path.endsWith(`/tickets/${TICKET_ID}/events`))
            return [200, { object: "list", data: [events[0], output, missing], next_cursor: null }];
          if (path.endsWith(`/files/${"3".repeat(32)}`)) return [404, {}];
          if (path === filePath)
            return [
              200,
              {
                id: fileId,
                type: "artifact",
                filename,
                url: filePath + "/content",
                content_type: contentType,
                bytes: 4,
              },
            ];
          if (path === filePath + "/content")
            return [200, new Response("data", { headers: { "Content-Type": contentType } })];
          if (path === filePath + "/comments")
            return [200, { object: "list", data: [], next_cursor: null }];
          return undefined;
        },
      });
      renderHome(true);
      const panel = await openTicketCard();
      const activity = within(
        await within(panel).findByRole("region", { name: "Ticket activity" }),
      );
      expect(
        (await activity.findByText("Attachment unavailable: gone.png")).closest("button"),
      ).toBeNull();
      if (source === "image") {
        const linked =
          contentType === "video/mp4"
            ? await activity.findByLabelText("linked")
            : await activity.findByRole("img", { name: "linked" });
        expect(linked.closest("a")).toHaveAttribute("href", "https://example.test/report");
        expect(linked.closest("button")).toBeNull();
        const fileLink =
          contentType === "video/mp4"
            ? await activity.findByLabelText("file link")
            : await activity.findByRole("img", { name: "file link" });
        expect(fileLink.closest("a")).toHaveAttribute(
          "href",
          `${window.location.origin}/projects/${PROJECT_ID}?projectId=${PROJECT_ID}&artifact=${fileId}`,
        );
        expect(fileLink.closest("button")).toBeNull();
        if (contentType === "video/mp4")
          expect(await activity.findByLabelText(filename, { selector: "video" })).toHaveAttribute(
            "controls",
          );
      }
      if (isLink || source === "attachment")
        expect(recorded.filter(({ path }) => path.startsWith(filePath))).toHaveLength(0);
      const opener = await activity.findByRole(
        isLink || source === "attachment" ? "link" : "button",
        {
          name:
            source === "image" || (source === "output" && contentType === "image/png")
              ? `Open ${filename}`
              : filename,
        },
      );
      if (["attachment", "code-link", "untitled-link"].includes(source))
        expect(opener).not.toHaveAttribute("title");
      if (source === "link") expect(opener).toHaveAttribute("title", "Project file");
      if (isLink) {
        expect(opener.tagName).toBe("A");
        expect(opener).toHaveAttribute(
          "href",
          `${window.location.origin}${basePath}/projects/${PROJECT_ID}?projectId=${PROJECT_ID}&artifact=${fileId}`,
        );
        expect(opener).toHaveTextContent(filename);
        expect(opener.querySelector("svg")).toBeNull();
        expect(opener.querySelector(".break-all")).toBeNull();
        if (source === "code-link") {
          const code = within(opener).getByText(filename, { selector: "code" });
          const event = new MouseEvent("contextmenu", {
            bubbles: true,
            cancelable: true,
            button: 2,
          });
          expect(fireEvent(code, event)).toBe(true);
          expect(event.defaultPrevented).toBe(false);
          expect(screen.queryByRole("menuitem", { name: "Copy path" })).toBeNull();
        }
        for (const [type, options] of [
          ["click", { ctrlKey: true }],
          ["click", { metaKey: true }],
          ["click", { shiftKey: true }],
          ["click", { altKey: true }],
          ["auxclick", { button: 1 }],
          ["contextmenu", { button: 2 }],
        ] as const) {
          const event = new MouseEvent(type, { bubbles: true, cancelable: true, ...options });
          expect(fireEvent(opener, event)).toBe(true);
          expect(event.defaultPrevented).toBe(false);
          expect(screen.queryByRole("dialog", { name: filename })).toBeNull();
        }
        expect(recorded.filter(({ path }) => path.startsWith(filePath))).toHaveLength(0);
      }
      if (activation === "Enter") {
        opener.focus();
        expect(opener).toHaveFocus();
        await userEvent.setup().keyboard("{Enter}");
      } else fireEvent.click(opener);
      const viewer = await screen.findByRole("dialog", { name: filename });
      expect(viewer).toBeVisible();
      await waitFor(() =>
        expect(recorded).toContainEqual({ method: "GET", path: filePath, body: undefined }),
      );
    },
  );

  // Settled prefetches must count as mount reads before live activity refreshes the listing.
  it("shows a pull request an agent links while the ticket is open", async () => {
    let activity: ((frame: SessionUpdatesFrame) => void) | undefined;
    vi.mocked(watchTicketActivity).mockImplementation((_ticket, listener) => {
      activity = listener;
      return () => {
        activity = undefined;
      };
    });
    const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
    const pullRequest = "https://github.com/example/repo/pull/7";
    const output = {
      id: "event-2",
      ticket_id: TICKET_ID,
      position: 2,
      kind: "output",
      user_id: "owner@example.com",
      session_id: null,
      payload: { type: "pull_request", url: pullRequest },
      created_at: 1_700_000_200,
    };
    let linked = false;
    let listingReads = 0;
    let attachmentReads = 0;
    let client: QueryClient;
    const page = (data: unknown[]) => ({ object: "list", data, next_cursor: null });
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: async (method, path) => {
        if (method === "GET" && path === ticketPath) {
          await waitFor(() => {
            expect(
              client.getQueryState(factoryKeys.ticketPullRequests(PROJECT_ID, TICKET_ID))?.status,
            ).toBe("success");
            expect(
              client.getQueryState(factoryKeys.ticketAttachments(PROJECT_ID, TICKET_ID))?.status,
            ).toBe("error");
          });
        }
        if (path === `${ticketPath}/events`)
          return [200, page(linked ? [...events, output] : events)];
        if (path === `${ticketPath}/pull-requests`) {
          listingReads += 1;
          return [200, page(linked ? [{ url: pullRequest }] : [])];
        }
        if (path === `${ticketPath}/attachments`) {
          attachmentReads += 1;
          return [404, { error: { code: "not_found", message: "Not found" } }];
        }
        return undefined;
      },
    });
    client = renderHome(true, "/projects/Payments", { push: true });
    const panel = await openTicketCard();
    await within(panel).findByText("Seen on staging too.");
    // Editors can attach a PR even before any links arrive.
    await waitFor(() => expect(listingReads).toBe(1));
    await waitFor(() =>
      expect(
        client.getQueryState(factoryKeys.ticketAttachments(PROJECT_ID, TICKET_ID))?.status,
      ).toBe("error"),
    );
    expect(attachmentReads).toBe(1);
    const emptySection = await within(panel).findByRole("region", { name: "Pull requests" });
    expect(within(emptySection).getByRole("button", { name: "Attach PR" })).toBeEnabled();
    expect(within(emptySection).queryByRole("link")).toBeNull();
    // The agent's output arrives live; its pull request shows without reopening the ticket.
    linked = true;
    act(() =>
      activity?.({
        type: "ticket_activity",
        project_id: PROJECT_ID,
        ticket_id: TICKET_ID,
        position: 2,
      }),
    );
    const pullRequests = await within(panel).findByRole("region", { name: "Pull requests" });
    expect(
      await within(pullRequests).findByRole("link", { name: /example\/repo #7/ }),
    ).toHaveAttribute("href", pullRequest);
    await waitFor(() => expect(listingReads).toBe(2));
    expect(attachmentReads).toBe(1);
  });

  it.each([
    { name: "owner", owned: true, level: LEVEL_MANAGE, ownFlag: true, shown: true },
    {
      name: "Manager without their own flag",
      owned: false,
      level: LEVEL_MANAGE,
      ownFlag: false,
      shown: true,
    },
    { name: "Editor", owned: false, level: LEVEL_EDIT, ownFlag: true, shown: false },
  ])("offers the $name Share in the project menu only to manage access", async (access) => {
    const recorded = serve({ owned: access.owned, level: access.level });
    const client = renderHome(access.ownFlag, undefined, { factoryAvailable: true, title: true });
    expect(await screen.findByRole("tab", { name: "Team" })).toBeInTheDocument();
    // Share lives only in the project menu, not the board toolbar.
    expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
    openProjectMenu();
    expect(screen.queryByRole("menuitem", { name: "Share" }) !== null).toBe(access.shown);
    // The share list is read only once the dialog opens.
    expect(recorded.some((request) => request.path.includes("/factory/shares"))).toBe(false);
    if (!access.shown) return;
    fireEvent.click(screen.getByRole("menuitem", { name: "Share" }));
    expect(await screen.findByTestId("factory-share-dialog")).toBeInTheDocument();
    await waitFor(() =>
      expect(recorded.some((request) => request.path.includes("/factory/shares"))).toBe(true),
    );
    // Losing Manager elsewhere closes the dialog for good.
    act(() =>
      client.setQueryData<FactorySettings>(
        factoryKeys.settings(PROJECT_ID),
        (settings) => settings && { ...settings, permission_level: LEVEL_READ },
      ),
    );
    await waitFor(() => expect(screen.queryByTestId("factory-share-dialog")).toBeNull());
    // Getting Manager back offers Share again, but doesn't reopen the dialog.
    act(() =>
      client.setQueryData<FactorySettings>(
        factoryKeys.settings(PROJECT_ID),
        (settings) => settings && { ...settings, permission_level: LEVEL_MANAGE },
      ),
    );
    openProjectMenu();
    expect(await screen.findByRole("menuitem", { name: "Share" })).toBeInTheDocument();
    expect(screen.queryByTestId("factory-share-dialog")).toBeNull();
  });

  it("drops Share and keeps the board once a Manager gives up Manager", async () => {
    identity.owner = "owner@example.com";
    // Downgrading the signed-in viewer's own grant asks first.
    const project = `/v1/projects/${PROJECT_ID}`;
    let level = LEVEL_MANAGE;
    serve({
      owned: false,
      level: LEVEL_MANAGE,
      override: (method, path, body) => {
        if (path === `${project}/factory/shares` && method === "GET") {
          const own = level === LEVEL_MANAGE ? "manager" : "viewer";
          const share = { user_id: "owner@example.com", level: own, factory_enabled: true };
          return [200, { object: "list", data: [share], next_cursor: null }];
        }
        if (path === `${project}/factory/shares/owner%40example.com` && method === "PUT") {
          level = LEVEL_READ;
          const granted = (body as { level: string }).level;
          return [200, { user_id: "owner@example.com", level: granted, factory_enabled: true }];
        }
        if (path === `${project}/factory` && level !== LEVEL_MANAGE) {
          const stages = [{ id: "open", name: "Open" }];
          return [
            200,
            {
              project_id: PROJECT_ID,
              enabled: true,
              mandate: "",
              stages: { stages, initial_stage_id: "open" },
              permission_level: level,
            },
          ];
        }
        return undefined;
      },
    });
    renderHome(true, undefined, { title: true });
    await screen.findByTestId("factory-ticket-board");
    openProjectMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Share" }));
    const dialog = await screen.findByTestId("factory-share-dialog");
    fireEvent.pointerDown(
      await within(dialog).findByRole("combobox", { name: "Level for owner@example.com" }),
      { button: 0, pointerType: "mouse" },
    );
    fireEvent.click(await screen.findByRole("option", { name: "Viewer" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Give up Manager" }));
    await waitFor(() => expect(screen.queryByTestId("factory-share-dialog")).toBeNull());
    expect(screen.getByTestId("factory-ticket-board")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Team" })).toBeInTheDocument();
    // The menu offers Share only to those who can manage access.
    openProjectMenu();
    expect(await screen.findByRole("menuitem", { name: "View mandate" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Share" })).toBeNull();
  });

  it.each([
    { name: "Editor", owned: false, level: LEVEL_EDIT },
    { name: "Manager", owned: false, level: LEVEL_MANAGE },
    { name: "owner", owned: true, level: LEVEL_MANAGE },
  ])("lets the $name file a ticket and comment on it", async ({ owned, level }) => {
    let postedComment: string | null = null;
    const recorded = serve({
      owned,
      level,
      extraSettings: () => ({
        work_rules: {
          format: 3,
          approvals: [],
          kinds: [{ id: "kind-generated", name: "Announcement" }],
        },
      }),
      override: (method, path, body) => {
        if (
          level === LEVEL_EDIT &&
          method === "GET" &&
          path === `/v1/projects/${PROJECT_ID}/tickets/${NEW_TICKET_ID}`
        )
          return [
            200,
            ticket({ id: NEW_TICKET_ID, labels: [{ key: "kind", value: "kind-generated" }] }),
          ];
        if (method === "POST" && path.endsWith("/comments"))
          postedComment = (body as { text: string }).text;
        if (
          method === "GET" &&
          path === `/v1/projects/${PROJECT_ID}/tickets/${NEW_TICKET_ID}/events`
        )
          return [
            200,
            {
              data:
                postedComment === null
                  ? []
                  : [
                      {
                        ...events[1],
                        ticket_id: NEW_TICKET_ID,
                        payload: { text: postedComment, audience: "human" },
                      },
                    ],
              next_cursor: null,
            },
          ];
        return undefined;
      },
    });
    renderHome(true);
    fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "Add an audit log" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
      target: { value: "Record who changed what." },
    });
    const picker = screen.getByRole("button", { name: "Ticket kind" });
    expect(picker).toHaveTextContent("No kind");
    if (level === LEVEL_EDIT) {
      fireEvent.pointerDown(picker, { button: 0, pointerType: "mouse", ctrlKey: false });
      fireEvent.click(await screen.findByRole("menuitemradio", { name: "Announcement" }));
      expect(picker).toHaveTextContent("Announcement");
    }
    fireEvent.click(screen.getByRole("button", { name: "Create ticket" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${NEW_TICKET_ID}`),
    );
    expect(recorded).toContainEqual({
      method: "POST",
      path: `/v1/projects/${PROJECT_ID}/tickets`,
      body: {
        title: "Add an audit log",
        description: "Record who changed what.",
        ...(level === LEVEL_EDIT ? { labels: [{ key: "kind", value: "kind-generated" }] } : {}),
      },
    });

    const panel = await screen.findByTestId("factory-ticket-panel");
    if (level === LEVEL_EDIT)
      expect(await within(panel).findByText("kind: Announcement")).toBeVisible();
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
    expect(await within(panel).findByText("Starting on this.")).toBeInTheDocument();
    expect(within(panel).queryByRole("alert")).toBeNull();
  });

  it("drops an unsent comment on a ticket removed while it's open, and a late post keeps it dropped", async () => {
    const emitFrame = captureSessionFrames();
    let posted!: (reply: Reply) => void;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) =>
        method === "POST" && path.endsWith("/comments")
          ? new Promise<Reply>((resolve) => {
              posted = resolve;
            })
          : undefined,
    });
    renderHome(true);
    const panel = await openTicketCard();
    const box = await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Posted" } });
    fireEvent.keyDown(box, { key: "Enter", ctrlKey: true });
    await within(panel).findByRole("button", { name: "Posting…" });
    fireEvent.change(box, { target: { value: "Half a thought" } });
    const drafts = () =>
      Object.keys(sessionStorage).filter((key) => key.includes("factory-tickets"));
    expect(drafts()).toHaveLength(1);
    act(() => emitFrame({ type: "ticket_removed", project_id: PROJECT_ID, ticket_id: TICKET_ID }));
    await within(panel).findByRole("alert");
    expect(drafts()).toEqual([]);
    await act(async () => {
      posted([200, { ticket: ticket(), comment: { ...events[1], position: 2 } }]);
    });
    expect(drafts()).toEqual([]);
  });

  it("on a 401 reading the project, keeps, for after signing in again, its unsent new ticket", async () => {
    let refused = false;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) =>
        refused && path === `/v1/projects/${PROJECT_ID}/factory`
          ? [401, { error: { message: "No" } }]
          : undefined,
    });
    const client = renderHome(true);
    const draftsFor = await seedNewTicketDrafts();
    refused = true;
    await act(() => client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) }));
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.settings(PROJECT_ID))?.status).toBe("error"),
    );
    expect(draftsFor(PROJECT_ID)).toHaveLength(1);
    expect(draftsFor("other-project")).toHaveLength(1);
  });

  it("keeps an unsent new ticket across closing the form, and files it with Ctrl+Enter", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true);
    fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "Add an audit log" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
      target: { value: "Record who changed what." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    cleanup();
    const recorded = serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true);
    fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Add an audit log");
    const description = screen.getByRole("textbox", { name: "Description" });
    expect(screen.queryByRole("dialog", { name: "New ticket" })).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent("ticket=new");
    const board = screen.getByRole("region", { name: "Open" });
    fireEvent.click(screen.getByRole("button", { name: "Expand ticket" }));
    expect(description).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Restore ticket panel" }));
    expect(screen.getByRole("region", { name: "Open" })).toBe(board);
    expect(description).toHaveValue("Record who changed what.");
    expect(recorded.some((request) => request.method === "POST")).toBe(false);
    fireEvent.keyDown(description, { key: "Enter", ctrlKey: true });
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${NEW_TICKET_ID}`),
    );
    expect(recorded).toContainEqual({
      method: "POST",
      path: `/v1/projects/${PROJECT_ID}/tickets`,
      body: { title: "Add an audit log", description: "Record who changed what." },
    });
    // A filed ticket leaves no draft behind for the next one.
    expect(Object.keys(sessionStorage).filter((key) => key.includes("factory-tickets"))).toEqual(
      [],
    );
  });

  it.each(["leave", "reopen", "edit", "leave, return and edit"])(
    "handles a closed creation response after %s",
    async (action) => {
      let complete!: (reply: Reply) => void;
      const recorded = serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (method, path) =>
          method === "POST" && path.endsWith("/tickets")
            ? new Promise<Reply>((resolve) => {
                complete = resolve;
              })
            : undefined,
      });
      renderHome(true);
      fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
      fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
        target: { value: "Slow creation" },
      });
      fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
        target: { value: "Keep this description" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Create ticket" }));
      await screen.findByRole("button", { name: "Creating…" });
      fireEvent.click(screen.getByRole("button", { name: "Close ticket" }));
      if (action.startsWith("leave")) {
        fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
      }
      if (action === "leave, return and edit") {
        fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
      }
      if (action !== "leave") {
        fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
        expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Slow creation");
        expect(screen.getByRole("button", { name: "Creating…" })).toBeDisabled();
        fireEvent.submit(screen.getByRole("textbox", { name: "Title" }).closest("form")!);
        expect(
          recorded.filter(
            (request) => request.method === "POST" && request.path.endsWith("/tickets"),
          ),
        ).toHaveLength(1);
        if (action.endsWith("edit"))
          fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
            target: { value: "Different draft" },
          });
      }
      await act(async () => {
        complete([200, ticket({ id: NEW_TICKET_ID })]);
      });
      // Filing clears the draft even once the form has gone, unless it was edited meanwhile, in
      // that form or one opened since.
      const edited = action.endsWith("edit");
      const drafts = Object.keys(sessionStorage).filter((key) => key.includes("factory-tickets"));
      expect(drafts).toHaveLength(edited ? 2 : 0);
      if (action === "leave")
        expect(screen.getByTestId("location")).toHaveTextContent(/^\/elsewhere$/);
      else {
        expect(screen.getByTestId("location")).toHaveTextContent(
          /^\/projects\/Payments\?ticket=new$/,
        );
        expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue(
          edited ? "Different draft" : "",
        );
        expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(
          edited ? "Keep this description" : "",
        );
      }
    },
  );

  it("shows a write the server refuses as an inline error", async () => {
    const recorded = serve({
      owned: false,
      level: LEVEL_EDIT,
      override: (method, path, body) =>
        method === "POST" && (path.endsWith("/comments") || path.endsWith("/tickets"))
          ? [
              403,
              {
                error: {
                  code: "forbidden",
                  message: path.endsWith("/tickets")
                    ? "Ticket creation was refused"
                    : "This needs Editor access to the project",
                },
              },
            ]
          : method === "PATCH"
            ? [
                409,
                {
                  error: {
                    code: "conflict",
                    message: (body as { stage_id?: string }).stage_id
                      ? "Stage change was refused"
                      : "This ticket has reached its activity limit",
                  },
                },
              ]
            : undefined,
    });
    renderHome(true);
    fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
    fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
      target: { value: "Refused ticket" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
      target: { value: "Keep this creation draft" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create ticket" }));
    expect(
      await within(screen.getByRole("region", { name: "New ticket" })).findByRole("alert"),
    ).toHaveTextContent("You can't do this: Ticket creation was refused");
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveValue("Refused ticket");
    expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(
      "Keep this creation draft",
    );
    fireEvent.click(screen.getByRole("button", { name: "Close ticket" }));
    const panel = await openTicketCard();
    fireEvent.change(await within(panel).findByRole("textbox", { name: "Comment" }), {
      target: { value: "Can I still comment?" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Comment" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      "You can't do this: This needs Editor access to the project",
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Edit description" }));
    fireEvent.change(within(panel).getByRole("textbox", { name: "Description" }), {
      target: { value: "Keep my description" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Save" }));
    expect(
      await within(panel).findByText("Not saved: This ticket has reached its activity limit"),
    ).toHaveAttribute("role", "alert");
    await waitFor(() => expect(within(panel).getByRole("button", { name: "Save" })).toBeEnabled());
    expect(recorded).toContainEqual({
      method: "PATCH",
      path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
      body: { description: "Keep my description" },
    });
    expect(within(panel).getByRole("textbox", { name: "Description" })).toHaveValue(
      "Keep my description",
    );
    // The draft survives the refusal.
    expect(within(panel).getByRole("textbox", { name: "Comment" })).toHaveValue(
      "Can I still comment?",
    );

    fireEvent.keyDown(within(panel).getByRole("combobox", { name: "Stage" }), { key: "ArrowDown" });
    fireEvent.click(await screen.findByRole("option", { name: "Done" }));
    await waitFor(() =>
      expect(
        within(panel)
          .getAllByRole("alert")
          .map((alert) => alert.textContent),
      ).toContain("Not saved: Stage change was refused"),
    );
    expect(recorded).toContainEqual({
      method: "PATCH",
      path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
      body: { stage_id: "done" },
    });
    expect(within(panel).getByRole("combobox", { name: "Stage" })).toHaveTextContent("Open");
    expect(within(panel).getByRole("combobox", { name: "Stage" })).toBeEnabled();
    expect(screen.getByTestId("factory-ticket-board")).toBeInTheDocument();
  });
});

describe("Factory board cursor and draft handling", () => {
  it("refuses shared projects with the same name across pages", async () => {
    const recorded = serve({
      owned: false,
      level: LEVEL_EDIT,
      override: (_method, path, _body, url) => {
        if (path !== "/v1/factory/shared-projects") return;
        return [
          200,
          {
            data: [
              { id: url.searchParams.has("after") ? NEW_TICKET_ID : PROJECT_ID, name: "Payments" },
            ],
            next_cursor: url.searchParams.has("after") ? null : "next",
          },
        ];
      },
    });
    renderHome(true);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "More than one shared project has this name",
    );
    expect(screen.queryByTestId("factory-ticket-board")).toBeNull();
    expect(screen.queryByRole("button", { name: "New ticket" })).toBeNull();
    expect(
      recorded.some(
        (request) => request.path.includes("/tickets") || request.path.endsWith("/factory"),
      ),
    ).toBe(false);
  });

  it.each(["/projects/Payments", "/projects/Payments?view=files"])(
    "offers a plain New ticket button from %s",
    async (entry) => {
      serve({ owned: true, level: LEVEL_EDIT });
      renderHome(true, entry);
      expect(await screen.findByRole("button", { name: "New ticket" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "New session" })).toBeNull();
      const create = screen.getByRole("button", { name: "New ticket" });
      fireEvent.click(create);
      fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(create).toHaveFocus());
      // Keep the Factory-only create action plain without changing its dialog or focus return.
      expect(screen.queryByRole("button", { name: "More create options" })).toBeNull();
      expect(screen.queryByRole("menuitem", { name: "New session" })).toBeNull();
      if (entry.includes("view=files"))
        expect(await screen.findByRole("region", { name: "Project files" })).toBeInTheDocument();
    },
  );

  it.each([false, true])(
    "returns from a file's Ticket link to its originating Files folder (phone=%s)",
    async (phone) => {
      viewport.phone = phone;
      if (phone) {
        vi.mocked(useProjectFolderMenu).mockReturnValue({
          actions: {},
          dialogs: null,
        } as unknown as ReturnType<typeof useProjectFolderMenu>);
      }
      serve({
        owned: true,
        level: LEVEL_READ,
        override: (_method, path) =>
          path === `/v1/projects/${PROJECT_ID}/files`
            ? [
                200,
                {
                  data: [
                    {
                      id: "file",
                      title: "Linked notes",
                      filename: "notes.txt",
                      folder: "design/research",
                      content_type: "text/plain",
                      bytes: 12,
                      created_at: 0,
                      ticket_id: TICKET_ID,
                    },
                  ],
                  next_cursor: null,
                },
              ]
            : undefined,
      });
      renderHome(true, "/projects/Payments?view=files&folder=design%2Fresearch");
      const files = await screen.findByRole("region", { name: "Project files" });
      fireEvent.click(await within(files).findByRole("link", { name: "Ticket" }));
      const ticketPanel = await screen.findByRole("complementary", { name: "Ticket" });
      expect(ticketPanel).toBeInTheDocument();
      expect(screen.queryByRole("region", { name: "Project files" })).toBeNull();
      if (phone) {
        const back = within(ticketPanel).getByRole("link", { name: "Back to board" });
        back.focus();
        fireEvent.click(back);
      } else fireEvent.click(screen.getByRole("button", { name: "Close ticket" }));
      expect(await screen.findByRole("button", { name: /Linked notes/ })).toBeInTheDocument();
      expect(screen.getByTestId("location")).toHaveTextContent(
        "tool=files&folder=design%2Fresearch",
      );
      expect(screen.getByTestId("location")).not.toHaveTextContent("ticket=");
      const filesPanel = screen.getByRole("tabpanel", { name: "Files" });
      await waitFor(() =>
        expect(within(filesPanel).getByRole("heading", { name: /Files/ })).toHaveFocus(),
      );
      fireEvent.click(screen.getByRole("button", { name: /Linked notes/ }));
      expect(await screen.findByRole("dialog")).toBeInTheDocument();
      fireEvent.keyDown(document, { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(screen.getByRole("region", { name: "Project files" })).toBeInTheDocument();
      expect(screen.getByTestId("location")).toHaveTextContent(
        "tool=files&folder=design%2Fresearch",
      );
    },
  );

  it("opens a newly created ticket from Files", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true, "/projects/Payments?view=files");
    expect(await screen.findByRole("region", { name: "Project files" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "New ticket" }));
    fireEvent.change(await screen.findByRole("textbox", { name: "Title" }), {
      target: { value: "New work" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create ticket" }));
    expect(await screen.findByRole("complementary", { name: "Ticket" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Project files" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Close ticket" }));
    expect(await screen.findByRole("region", { name: "Project files" })).toBeInTheDocument();
  });

  it("resets Files drafts when the selected project identity changes with cached settings", async () => {
    const replacement = "ccccccccccccccccdddddddddddddddd";
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) =>
        path.startsWith(`/v1/projects/${replacement}/`)
          ? [200, path.endsWith("/summary") ? { stages: [] } : { data: [], next_cursor: null }]
          : undefined,
    });
    const client = renderHome(true, "/projects/Payments?view=files");
    fireEvent.pointerDown(
      within(await screen.findByRole("region", { name: "Project files" })).getByRole("button", {
        name: "New",
      }),
      { button: 0 },
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Folder" }));
    fireEvent.change(screen.getByRole("textbox", { name: "New folder name" }), {
      target: { value: "Previous project draft" },
    });
    act(() => {
      client.setQueryData(factoryKeys.settings(replacement), {
        ...client.getQueryData<FactorySettings>(factoryKeys.settings(PROJECT_ID)),
        project_id: replacement,
      });
      client.setQueryData(["projects"], [{ id: replacement, name: "Payments" }]);
    });
    await waitFor(() =>
      expect(screen.queryByRole("textbox", { name: "New folder name" })).toBeNull(),
    );
    fireEvent.pointerDown(
      within(screen.getByRole("region", { name: "Project files" })).getByRole("button", {
        name: "New",
      }),
      { button: 0 },
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "Folder" }));
    expect(screen.getByRole("textbox", { name: "New folder name" })).toHaveValue("");
  });

  it("keeps Files closed when a pending folder deletion finishes", async () => {
    let finishDelete!: () => void;
    const pendingDelete = new Promise<void>((resolve) => {
      finishDelete = resolve;
    });
    let deleteStarted = false;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: async (method, path) => {
        if (path !== `/v1/projects/${PROJECT_ID}/files/folders`) return undefined;
        if (method === "DELETE") {
          deleteStarted = true;
          await pendingDelete;
          return [200, { deleted: true }];
        }
        return [200, { data: [{ path: "design/notes", created_at: 0 }], next_cursor: null }];
      },
    });
    const client = renderHome(true, "/projects/Payments?view=files&folder=design%2Fnotes");
    fireEvent.click(await screen.findByRole("button", { name: "Remove folder" }));
    await waitFor(() => expect(deleteStarted).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "Close files" }));
    expect(screen.queryByRole("tabpanel", { name: "Files" })).toBeNull();
    finishDelete();
    await waitFor(() => expect(client.isMutating()).toBe(0));
    expect(screen.queryByRole("tabpanel", { name: "Files" })).toBeNull();
    expect(screen.getByTestId("location")).not.toHaveTextContent("tool=files");
  });

  it("keeps the board mounted when the Files tool opens and closes", async () => {
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {
        openRename: () => undefined,
        openSettings: () => undefined,
        openDelete: () => undefined,
        onMenuOpen: () => undefined,
        onMenuClose: () => undefined,
        onCloseAutoFocus: () => undefined,
      },
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    let refuseSettings = false;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) =>
        refuseSettings && path === `/v1/projects/${PROJECT_ID}/factory`
          ? [500, { error: { message: "Temporary settings failure" } }]
          : undefined,
    });
    const client = renderHome(true);
    const board = await screen.findByTestId("factory-ticket-board");
    board.scrollLeft = 96;
    await within(board).findByRole("link", { name: /Fix the login redirect/ });
    const laneScroller = screen.getByTestId("factory-lane-open").lastElementChild!;
    fireEvent.pointerDown(laneScroller);
    laneScroller.scrollTop = 148;
    fireEvent.scroll(laneScroller);
    const tool = screen.getByRole("tab", { name: "Files" });
    expect(tool.nextElementSibling).toBe(screen.getByRole("tab", { name: "Team" }));
    expect(screen.queryByRole("navigation", { name: "Project views" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Project files" })).toBeNull();
    fireEvent.click(tool);
    const panel = await screen.findByRole("tabpanel", { name: "Files" });
    expect(screen.getByTestId("factory-ticket-board")).toBe(board);
    expect(board.closest("[hidden]")).toBeNull();
    expect(tool).toHaveAttribute("aria-selected", "true");
    expect(within(panel).getByRole("button", { name: "Upload" })).toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: "New" })).toBeInTheDocument();
    await waitFor(() =>
      expect(within(panel).getByRole("heading", { name: /Files/ })).toHaveFocus(),
    );
    fireEvent.pointerDown(within(panel).getByRole("button", { name: "New" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Folder" }));
    const draft = within(panel).getByRole("textbox", { name: "New folder name" });
    fireEvent.change(draft, { target: { value: "Keep during transient failure" } });
    refuseSettings = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
      // Let the failed refresh reach the page before checking what survived it.
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(screen.getByRole("tabpanel", { name: "Files" })).toBe(panel);
    expect(draft).toHaveValue("Keep during transient failure");
    expect(draft).toBeInTheDocument();
    refuseSettings = false;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Close files" }));
    expect(screen.queryByRole("tabpanel", { name: "Files" })).toBeNull();
    expect(screen.getByTestId("factory-ticket-board")).toBe(board);
    expect(board.closest("[hidden]")).toBeNull();
    expect(board.scrollLeft).toBe(96);
    expect(screen.getByTestId("factory-lane-open").lastElementChild).toBe(laneScroller);
    expect(laneScroller.scrollTop).toBe(148);
    expect(tool).toHaveFocus();
    expect(tool).toHaveAttribute("aria-selected", "false");
    expect(screen.getByTestId("location")).not.toHaveTextContent("tool=files");
    fireEvent.click(tool);
    await screen.findByRole("tabpanel", { name: "Files" });
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(screen.queryByRole("tabpanel", { name: "Files" })).toBeNull();
    expect(tool).toHaveFocus();
  });

  it("switches to Files while the session composer is open", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    useProjectComposerStore.getState().setOpen(true);
    renderHome(true);
    expect(await screen.findByTestId("project-floating-composer")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("tab", { name: "Files" }));
    expect(await screen.findByRole("region", { name: "Project files" })).toBeInTheDocument();
    expect(screen.queryByTestId("project-floating-composer")).toBeNull();
  });

  it.each([
    { level: LEVEL_EDIT, factory: false },
    { level: LEVEL_READ, factory: true },
  ])(
    "prevents session filing from a shared board (level=$level, factory=$factory)",
    async ({ level, factory }) => {
      const recorded = serve({ owned: false, level });
      useProjectComposerStore.getState().setOpen(true);
      renderHome(factory, undefined, { factoryAvailable: true });
      expect(screen.queryByRole("button", { name: "New session" })).toBeNull();
      expect(screen.queryByTestId("project-floating-composer")).toBeNull();
      expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "More create options" })).toBeNull();
      expect(screen.queryByRole("button", { name: "New session" })).toBeNull();
      expect(screen.queryByTestId("project-floating-composer")).toBeNull();
      if (level === LEVEL_EDIT) {
        fireEvent.click(screen.getByRole("button", { name: "New ticket" }));
        expect(await screen.findByRole("region", { name: "New ticket" })).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      } else expect(screen.queryByRole("button", { name: "New ticket" })).toBeNull();
      expect(recorded.filter(({ method }) => method !== "GET")).toEqual([]);
      expect(screen.queryByTestId("sessions-board")).toBeNull();
    },
  );

  it("allows personal filing only after a shared-name lookup confirms no match", async () => {
    let finish!: (reply: Reply) => void;
    const response = new Promise<Reply>((resolve) => {
      finish = resolve;
    });
    let failed = false;
    serve({
      owned: false,
      level: LEVEL_READ,
      override: (_method, path) => {
        if (path === "/v1/factory/shared-projects") return failed ? [500, {}] : response;
        return undefined;
      },
    });
    const client = renderHome(true);
    await waitFor(() =>
      expect(client.getQueryState(["factory-shared-project", "Payments"])?.fetchStatus).toBe(
        "fetching",
      ),
    );
    expect(screen.queryByRole("button", { name: "New session" })).toBeNull();
    await act(async () => {
      finish([200, { data: [], next_cursor: null }]);
    });
    fireEvent.click(await screen.findByRole("button", { name: "New session" }));
    expect(screen.getByTestId("project-floating-composer")).toBeInTheDocument();
    failed = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["factory-shared-project", "Payments"] });
    });
    await waitFor(() => expect(screen.queryByRole("button", { name: "New session" })).toBeNull());
    expect(screen.queryByTestId("project-floating-composer")).toBeNull();
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn’t load this project’s board.",
    );
    failed = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("button", { name: "New session" })).toBeInTheDocument();
    expect(screen.getByTestId("project-floating-composer")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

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

  it("restores ticket detail controls after an initial request failure and retry", async () => {
    let unavailable = true;
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) =>
        method === "GET" &&
        path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}` &&
        unavailable
          ? [500, {}]
          : undefined,
    });
    renderHome(true);
    const panel = await openTicketCard();
    expect(await within(panel).findByRole("alert")).toHaveTextContent("Couldn’t load this ticket.");
    expect(within(panel).queryByRole("button", { name: "Edit description" })).toBeNull();
    unavailable = false;
    fireEvent.click(within(panel).getByRole("button", { name: "Try again" }));
    expect(await within(panel).findByRole("button", { name: "Edit description" })).toBeEnabled();
    expect(within(panel).getByRole("combobox", { name: "Stage" })).toHaveTextContent("Open");
    expect(within(panel).getByRole("textbox", { name: "Comment" })).toBeInTheDocument();
    expect(
      recorded.filter(
        ({ method, path }) =>
          method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
      ),
    ).toHaveLength(2);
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
    act(() => useProjectComposerStore.getState().setOpen(true));
    expect(await screen.findByTestId("project-floating-composer")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load");
    expect(screen.getByTestId("project-floating-composer")).toBeInTheDocument();
    expect(screen.queryByTestId("sessions-board")).toBeNull();
    unavailable = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
  });

  it("retries the displayed settings failure despite a failed projects background refresh", async () => {
    let settingsUnavailable = true;
    let projectsUnavailable = false;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) => {
        if (
          (path.endsWith("/factory") && settingsUnavailable) ||
          (path === "/v1/sessions/projects" && projectsUnavailable)
        )
          return [500, {}];
        return undefined;
      },
    });
    const client = renderHome(true);
    await screen.findByRole("alert");
    projectsUnavailable = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["projects"] });
    });
    settingsUnavailable = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
  });

  it("stops shared project paging when a cursor repeats", async () => {
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      override: (_method, path) =>
        path === "/v1/factory/shared-projects"
          ? [200, { data: [], next_cursor: "repeat" }]
          : undefined,
    });
    renderHome(true);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load");
    expect(
      recorded.filter(({ path }) => path.startsWith("/v1/factory/shared-projects")),
    ).toHaveLength(2);
  });

  it("preserves text and pending comment state while resizing to a phone", async () => {
    let complete!: (reply: Reply) => void;
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) =>
        method === "POST" && path.endsWith("/comments")
          ? new Promise<Reply>((resolve) => {
              complete = resolve;
            })
          : undefined,
    });
    const client = renderHome(true);
    const panel = await openTicketCard();
    const draft = await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.change(draft, { target: { value: "First comment" } });
    fireEvent.click(within(panel).getByRole("button", { name: "Comment" }));
    await screen.findByRole("button", { name: "Posting…" });
    fireEvent.change(draft, { target: { value: "Next unsent comment" } });
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {},
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    await act(async () => {
      viewport.phone = true;
      client.setQueryData<FactorySettings>(
        factoryKeys.settings(PROJECT_ID),
        (settings) => settings && { ...settings, mandate: "phone posting" },
      );
    });
    await waitFor(() =>
      expect(screen.getByRole("complementary", { name: "Ticket" })).toHaveClass("w-full"),
    );
    expect(screen.getByRole("textbox", { name: "Comment" })).toBe(draft);
    expect(screen.getByRole("button", { name: "Posting…" })).toBeDisabled();
    fireEvent.submit(draft.closest("form")!);
    expect(
      recorded.filter(({ method, path }) => method === "POST" && path.endsWith("/comments")),
    ).toHaveLength(1);
    await act(async () => {
      viewport.phone = false;
      client.setQueryData<FactorySettings>(
        factoryKeys.settings(PROJECT_ID),
        (settings) => settings && { ...settings, mandate: "desktop posting" },
      );
    });
    await waitFor(() =>
      expect(screen.getByRole("complementary", { name: "Ticket" })).not.toHaveClass("w-full"),
    );
    expect(screen.getByRole("textbox", { name: "Comment" })).toBe(draft);
    await act(async () => {
      complete([200, {}]);
    });
    await screen.findByRole("button", { name: "Comment" });
    expect(draft).toHaveValue("Next unsent comment");
  });

  it("keeps the description's attachments usable while only the title saves", async () => {
    let current = ticket();
    let release = () => {};
    const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: async (method, path, body) => {
        if (path !== ticketPath) return undefined;
        if (method === "PATCH") {
          await new Promise<void>((resolve) => {
            release = resolve;
          });
          current = { ...current, ...(body as object) };
        }
        return [200, current];
      },
    });
    renderHome(true);
    const panel = await openTicketCard();
    fireEvent.click(await within(panel).findByRole("button", { name: "Edit description" }));
    const description = within(panel).getByRole("textbox", { name: "Description" });
    const form = description.closest("form")!;
    const attachControls = () => [
      within(form).getByRole("button", { name: "Attach media" }),
      within(form).getByLabelText("Attach images, videos or text files"),
    ];
    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    const title = within(panel).getByRole("textbox", { name: "Title" });
    fireEvent.change(title, { target: { value: "Renamed while describing" } });
    fireEvent.keyDown(title, { key: "Enter" });
    await waitFor(() =>
      expect(recorded.filter((request) => request.method === "PATCH")).toHaveLength(1),
    );
    for (const control of attachControls()) expect(control).toBeEnabled();
    await act(async () => release());
    expect(
      await within(panel).findByRole("heading", { name: "Renamed while describing" }),
    ).toBeInTheDocument();

    // A description save in flight still locks them.
    fireEvent.change(description, { target: { value: "A new description" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(recorded.filter((request) => request.method === "PATCH")).toHaveLength(2),
    );
    for (const control of attachControls()) expect(control).toBeDisabled();
    await act(async () => release());
    await waitFor(() =>
      expect(within(panel).queryByRole("textbox", { name: "Description" })).toBeNull(),
    );
  });

  it("attaches Markdown as a link that opens the file viewer, and refuses HTML", async () => {
    const notesId = "e".repeat(32);
    const filesPath = `/v1/projects/${PROJECT_ID}/files`;
    const notes = {
      id: notesId,
      filename: "notes.md",
      title: "notes.md",
      description: "",
      kind: "upload",
      content_type: "text/markdown",
      bytes: 7,
      created_at: 0,
      ticket_id: null,
      folder: "",
      user_id: null,
      session_id: null,
      url: `${filesPath}/${notesId}/content`,
    };
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        if (method === "POST" && path === filesPath) return [201, notes];
        if (method === "GET" && path === `${filesPath}/${notesId}`) return [200, notes];
        if (method === "GET" && path === `${filesPath}/${notesId}/comments`)
          return [200, { data: [], next_cursor: null }];
        if (method === "GET" && path === notes.url)
          return [
            200,
            new Response("# Notes", { headers: { "Content-Type": "text/plain; charset=utf-8" } }),
          ];
        return undefined;
      },
    });
    renderHome(true);
    const panel = await openTicketCard();
    fireEvent.click(await within(panel).findByRole("button", { name: "Edit description" }));
    const form = within(panel).getByRole("textbox", { name: "Description" }).closest("form")!;
    const input = within(form).getByLabelText("Attach images, videos or text files");
    const uploads = () =>
      recorded.filter((request) => request.method === "POST" && request.path === filesPath);
    fireEvent.change(input, {
      target: { files: [new File(["# Notes"], "notes.md", { type: "text/markdown" })] },
    });
    await waitFor(() => expect(uploads()).toHaveLength(1));
    const attached = await within(form).findByLabelText("Attached media");
    fireEvent.click(within(attached).getByRole("button", { name: "notes.md" }));
    const viewer = await screen.findByRole("dialog");
    expect(await within(viewer).findByRole("heading", { name: "Notes" })).toBeInTheDocument();
    fireEvent.click(within(viewer).getByRole("button", { name: /close/i }));

    fireEvent.change(input, {
      target: { files: [new File(["<p>Hi</p>"], "page.html", { type: "text/html" })] },
    });
    expect(await within(form).findByRole("alert")).toHaveTextContent(
      "Choose a supported image, video or text file",
    );
    expect(uploads()).toHaveLength(1);
  });

  it.each([
    ["an attached text file", (url: string) => ticketMediaMarkdown("notes.md", url, true)],
    ["a typed project-file link", (url: string) => `[notes.md](${url})`],
  ])(
    "opens the project file viewer on a plain primary click in a posted description with %s",
    async (_kind, link) => {
      const notesId = "f".repeat(32);
      const filesPath = `/v1/projects/${PROJECT_ID}/files`;
      const notes = {
        id: notesId,
        filename: "notes.md",
        title: "notes.md",
        description: "",
        kind: "upload",
        content_type: "text/markdown",
        bytes: 7,
        created_at: 0,
        ticket_id: null,
        folder: "",
        user_id: null,
        session_id: null,
        url: `${filesPath}/${notesId}/content`,
      };
      const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
      serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (method, path) => {
          if (method === "GET" && path === ticketPath)
            return [200, ticket({ description: `Read the notes.\n\n${link(notes.url)}` })];
          if (method === "GET" && path === `${filesPath}/${notesId}`) return [200, notes];
          if (method === "GET" && path === `${filesPath}/${notesId}/comments`)
            return [200, { data: [], next_cursor: null }];
          if (method === "GET" && path === notes.url)
            return [
              200,
              new Response("# Notes", { headers: { "Content-Type": "text/plain; charset=utf-8" } }),
            ];
          return undefined;
        },
      });
      renderHome(true);
      const panel = await openTicketCard();
      fireEvent.click(await within(panel).findByRole("link", { name: "notes.md" }));
      const viewer = await screen.findByRole("dialog");
      expect(await within(viewer).findByRole("heading", { name: "Notes" })).toBeInTheDocument();
    },
  );

  it("edits the title only from its pencil; leaving the field saves, Escape and ✕ cancel", async () => {
    let current = ticket();
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path, body, url) => {
        if (path === `/v1/projects/${PROJECT_ID}/tickets` && method === "GET")
          return [
            200,
            {
              data: url.searchParams.get("stage_id") === current.stage_id ? [current] : [],
              next_cursor: null,
            },
          ];
        if (path !== `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`) return;
        if (method === "PATCH") current = { ...current, ...(body as object) };
        return [200, current];
      },
    });
    renderHome(true);
    const panel = await openTicketCard();
    const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
    const titleField = () => within(panel).queryByRole("textbox", { name: "Title" });
    fireEvent.click(await within(panel).findByRole("heading", { name: "Fix the login redirect" }));
    expect(titleField()).toBeNull();

    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    expect(titleField()).toHaveFocus();
    expect(within(panel).queryByRole("button", { name: "Save" })).toBeNull();
    expect(within(panel).queryByRole("button", { name: "Cancel" })).toBeNull();
    fireEvent.change(titleField()!, { target: { value: "Escaped title draft" } });
    fireEvent.keyDown(titleField()!, { key: "Escape" });
    expect(titleField()).toBeNull();
    expect(within(panel).getByRole("button", { name: "Edit title" })).toHaveFocus();

    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    expect(titleField()).toHaveValue("Fix the login redirect");
    fireEvent.change(titleField()!, { target: { value: "Cancelled title draft" } });
    fireEvent.click(within(panel).getByRole("button", { name: "Cancel title edit" }));
    expect(titleField()).toBeNull();

    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    const input = titleField()!;
    expect(input).toHaveValue("Fix the login redirect");
    fireEvent.change(input, { target: { value: "Keep my title" } });
    // Tabbing to the field's own ✓ keeps the edit open; leaving the field saves it.
    await act(async () => within(panel).getByRole("button", { name: "Save title" }).focus());
    expect(titleField()).toBe(input);
    expect(input).toBeEnabled();
    expect(recorded.some((request) => request.method === "PATCH")).toBe(false);
    const comment = within(panel).getByRole("textbox", { name: "Comment" });
    act(() => comment.focus());
    await waitFor(() => expect(titleField()).toBeNull());
    expect(recorded.filter((request) => request.method === "PATCH")).toEqual([
      { method: "PATCH", path: ticketPath, body: { title: "Keep my title" } },
    ]);
    expect(
      await within(panel).findByRole("heading", { name: "Keep my title" }),
    ).toBeInTheDocument();
    expect(
      await within(screen.getByRole("region", { name: "Open" })).findByRole("link", {
        name: /Keep my title/,
      }),
    ).toBeInTheDocument();
    expect(comment).toHaveFocus();

    // As in session rename, an emptied title just closes and keeps the saved one.
    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    fireEvent.change(titleField()!, { target: { value: "   " } });
    act(() => comment.focus());
    expect(titleField()).toBeNull();
    expect(within(panel).getByRole("heading", { name: "Keep my title" })).toBeInTheDocument();

    // Enter saves once, even though focus then leaves the field.
    fireEvent.click(within(panel).getByRole("button", { name: "Edit title" }));
    fireEvent.change(titleField()!, { target: { value: "Saved once" } });
    fireEvent.keyDown(titleField()!, { key: "Enter" });
    act(() => comment.focus());
    expect(await within(panel).findByRole("heading", { name: "Saved once" })).toBeInTheDocument();
    expect(recorded.filter((request) => request.method === "PATCH")).toEqual([
      { method: "PATCH", path: ticketPath, body: { title: "Keep my title" } },
      { method: "PATCH", path: ticketPath, body: { title: "Saved once" } },
    ]);
  });

  it("pages linked sessions without dropping the earlier links", async () => {
    let unavailable = true;
    let moreUnavailable = true;
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      override: (_method, path, _body, url) => {
        if (!path.endsWith("/sessions")) return;
        if (unavailable || (url.searchParams.has("after") && moreUnavailable)) return [500, {}];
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
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      "Couldn’t load linked sessions",
    );
    unavailable = false;
    fireEvent.click(within(panel).getByRole("button", { name: "Try again" }));
    expect(await within(panel).findByRole("link", { name: /First session/ })).toHaveAttribute(
      "href",
      "/c/first-session",
    );
    fireEvent.click(within(panel).getByRole("button", { name: "Load more linked sessions" }));
    expect(await within(panel).findByRole("alert")).toHaveTextContent(
      "Couldn’t load more linked sessions",
    );
    expect(within(panel).getByRole("link", { name: /First session/ })).toBeInTheDocument();
    moreUnavailable = false;
    fireEvent.click(within(panel).getByRole("button", { name: "Try again" }));
    expect(await within(panel).findByRole("link", { name: /Second session/ })).toHaveAttribute(
      "href",
      "/c/second-session",
    );
    expect(within(panel).getByRole("link", { name: /First session/ })).toBeInTheDocument();
    expect(recorded.map((request) => request.path)).toContain(
      `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}/sessions?after=sessions-next&limit=50`,
    );
  });

  it("searches tickets and follows the server search cursor", async () => {
    let failed = true;
    let moreFailed = true;
    let complete!: (reply: Reply) => void;
    const recorded = serve({
      owned: true,
      level: LEVEL_READ,
      override: (_method, path, _body, url) => {
        if (!path.endsWith("/tickets/search")) return;
        if (failed)
          return new Promise<Reply>((resolve) => {
            complete = resolve;
          });
        if (!url.searchParams.has("after")) return [200, { data: [], next_cursor: "search-start" }];
        if (url.searchParams.get("after") === "search-next" && moreFailed) return [500, {}];
        return [
          200,
          url.searchParams.get("after") === "search-next"
            ? {
                data: [
                  {
                    ...ticket({ id: NEW_TICKET_ID, title: "Other login redirect" }),
                    match: { field: "title", snippet: "" },
                  },
                ],
                next_cursor: null,
              }
            : {
                data: [
                  {
                    ...ticket({ number: 309 }),
                    match: { field: "description", snippet: "The login redirect is broken" },
                  },
                  {
                    ...ticket({
                      id: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                      stage_id: "removed",
                      title: "Hidden login redirect",
                    }),
                    match: { field: "title", snippet: "" },
                  },
                ],
                next_cursor: "search-next",
              },
        ];
      },
    });
    renderHome(true);
    await screen.findByTestId("factory-ticket-board");
    act(() => useProjectBoardSearchStore.getState().setQuery("login redirect"));
    await screen.findByText("Searching…");
    await waitFor(() => expect(complete).toBeDefined());
    expect(screen.queryByText("No matching tickets")).toBeNull();
    await act(async () => {
      complete([500, {}]);
    });
    await screen.findByText("Couldn’t search tickets.");
    expect(screen.queryByText("No matching tickets")).toBeNull();
    failed = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    const more = await screen.findByRole("button", { name: "Search more tickets" });
    expect(screen.getByText("0+ matching tickets")).toBeInTheDocument();
    expect(screen.getByText("No matching tickets yet")).toBeInTheDocument();
    expect(screen.queryByText("No matching tickets")).toBeNull();
    fireEvent.click(more);
    expect(await screen.findByText("1+ matching tickets")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Hidden login redirect/ })).toBeNull();
    act(() => useProjectComposerStore.getState().setOpen(true));
    expect(screen.getByTestId("factory-ticket-search-results")).toHaveStyle({
      paddingBottom: "10rem",
    });
    fireEvent.click(await screen.findByRole("button", { name: "Search more tickets" }));
    await screen.findByText("Couldn’t search more tickets.");
    expect(screen.getByRole("link", { name: /Fix the login redirect/ })).toBeInTheDocument();
    expect(
      within(screen.getByRole("link", { name: /Fix the login redirect/ }).parentElement!).getByText(
        "T-309",
      ),
    ).toBeVisible();
    moreFailed = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    const legacyResult = await screen.findByRole("link", { name: /Other login redirect/ });
    expect(within(legacyResult.parentElement!).queryByTestId("factory-ticket-number")).toBeNull();
    expect(screen.queryByText("No matching tickets yet")).toBeNull();
    expect(recorded.map((request) => request.path)).toContain(
      `/v1/projects/${PROJECT_ID}/tickets/search?q=login+redirect&after=search-next`,
    );
  });

  it("lays search matches out in their stage lanes and flips to the list without searching again", async () => {
    const recorded = serve({
      owned: true,
      level: LEVEL_READ,
      override: (_method, path) =>
        path.endsWith("/tickets/search")
          ? [
              200,
              {
                data: [
                  { ...ticket(), match: { field: "title", snippet: "" } },
                  {
                    ...ticket({ id: NEW_TICKET_ID, stage_id: "done", title: "Login copy" }),
                    match: { field: "title", snippet: "" },
                  },
                ],
                next_cursor: null,
              },
            ]
          : undefined,
    });
    renderHome(true);
    await screen.findByTestId("factory-ticket-board");
    act(() => useProjectBoardSearchStore.getState().setQuery("login"));
    const lanes = await screen.findByTestId("factory-ticket-search-board");
    const lane = (name: string) => within(within(lanes).getByRole("region", { name }));
    expect(lane("Open").getByTestId("factory-ticket-card")).toHaveAccessibleName(
      "Fix the login redirect",
    );
    expect(lane("Done").getByTestId("factory-ticket-card")).toHaveAccessibleName("Login copy");
    expect(screen.queryByTestId("factory-ticket-search-result")).toBeNull();

    fireEvent.mouseDown(screen.getByRole("tab", { name: "List" }));
    expect(await screen.findAllByTestId("factory-ticket-search-result")).toHaveLength(2);
    expect(screen.queryByTestId("factory-ticket-search-board")).toBeNull();
    fireEvent.mouseDown(screen.getByRole("tab", { name: "Board" }));
    expect(await screen.findByTestId("factory-ticket-search-board")).toBeInTheDocument();
    expect(recorded.filter(({ path }) => path.includes("/tickets/search"))).toHaveLength(1);
  });
});

/** A role as the identities page lists it; a test overrides only what it reads. */
function rosterIdentity(overrides: Record<string, unknown>) {
  return {
    object: "project.identity",
    project_id: PROJECT_ID,
    is_lead: false,
    instructions: "",
    session_overrides: {},
    agent_id: null,
    active_session_id: null,
    created_by_session_id: null,
    created_at: 1_700_000_000,
    updated_at: null,
    router: false,
    reviewer: false,
    retired: null,
    ...overrides,
  };
}

/** Answers the project's identities with the Lead, whose session is lead-1, then *roles*. */
function serveRoster(...roles: Record<string, unknown>[]) {
  const lead = rosterIdentity({
    id: "orchestrator",
    name: "Lead",
    is_lead: true,
    active_session_id: "lead-1",
    router: true,
  });
  return (_method: string, path: string): Reply | undefined =>
    path === `/v1/projects/${PROJECT_ID}/identities`
      ? [
          200,
          {
            object: "list",
            data: [lead, ...roles.map((role) => rosterIdentity(role))],
            next_cursor: null,
            router_identity_id: null,
          },
        ]
      : undefined;
}

/** Answers the project's identities with just the Lead, whose session is *sessionId*. */
function serveLeadSession(sessionId: string | null) {
  const lead = rosterIdentity({
    id: "orchestrator",
    name: "Lead",
    is_lead: true,
    active_session_id: sessionId,
    router: true,
  });
  return (_method: string, path: string): Reply | undefined =>
    path === `/v1/projects/${PROJECT_ID}/identities`
      ? [200, { object: "list", data: [lead], next_cursor: null, router_identity_id: null }]
      : undefined;
}

describe("Set up my project", () => {
  const chat = useChatStore.getState();
  /** Shows a send in the chat it's pinned to, as the store's own echo does. */
  function echo(text: string, conversationId: string | undefined) {
    conversationRegistry.peek(conversationId ?? "")?.setState((state) => ({
      pendingUserMessages: [
        ...state.pendingUserMessages,
        { tempId: `pend_${text}`, content: [{ type: "input_text", text }] },
      ],
    }));
  }
  const send = vi.fn<ChatState["send"]>(async (text, _agentId, _files, opts) =>
    echo(text, opts?.pinnedConversationId),
  );
  const sendSlashCommand = vi.fn<ChatState["sendSlashCommand"]>(
    async (name, args, _agentId, opts) => echo(`/${name} ${args}`, opts?.pinnedConversationId),
  );
  beforeEach(() => {
    send.mockClear();
    sendSlashCommand.mockClear();
    useChatStore.setState({ send, sendSlashCommand });
    resetSetupRunsForTesting();
  });
  afterEach(() => {
    useChatStore.setState({ send: chat.send, sendSlashCommand: chat.sendSlashCommand });
    conversationRegistry.clear();
  });

  /** The Lead's session on a host and workspace, offering *skills* to its chat. */
  function serveLeadChat(skills: string[], harness = "claude-sdk") {
    return (_method: string, path: string): Reply | undefined => {
      if (path === "/v1/sessions/lead-1")
        return [
          200,
          {
            id: "lead-1",
            agent_id: "agent-lead",
            host_id: "host-1",
            workspace: "/work/payments",
            harness,
            project_id: PROJECT_ID,
            labels: { "omnigent.project_identity_id": "orchestrator" },
            created_at: 1,
          },
        ];
      if (path === "/v1/skills")
        return [200, { skills: skills.map((name) => ({ name, description: "" })) }];
      return undefined;
    };
  }

  it("lets the owner ask the Lead for an explanation or, with beta, team setup in the empty chat", async () => {
    const roster = serveRoster();
    const leadChat = serveLeadChat(["setup-project"]);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_MANAGE,
      betaAvailable: false,
      override: (method, path) => roster(method, path) ?? leadChat(method, path),
    });
    conversationRegistry.acquire("lead-1");
    const client = renderHome(true, "/c/lead-1", {
      fullSession: (
        <FactorySessionIdentity sessionId="lead-1" canGreetOwner>
          Empty chat
        </FactorySessionIdentity>
      ),
    });
    const explain = "Explain how Factories work";
    const setup = "Help me set up my team";
    const button = await screen.findByRole("button", { name: explain });
    expect(screen.queryByText(setup)).toBeNull();
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
    // Its echo would end the greeting, so this send shows nothing and the greeting stays.
    send.mockResolvedValueOnce(undefined);
    fireEvent.click(button);
    expect(button).toBeDisabled();
    expect(send).toHaveBeenCalledExactlyOnceWith(explain, "agent-lead", undefined, {
      pinnedConversationId: "lead-1",
      external: true,
    });
    client.setQueryData<FactorySettings>(
      factoryKeys.settings(PROJECT_ID),
      (settings) => settings && { ...settings, beta_available: true },
    );
    fireEvent.click(await screen.findByRole("button", { name: setup }));
    await waitFor(() =>
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith("setup-project", "", "agent-lead", {
        pinnedConversationId: "lead-1",
        onError: expect.any(Function),
        onDenied: expect.any(Function),
      }),
    );
  });

  it.each([
    ["the owner", true, LEVEL_EDIT, true, "", [], true, null],
    ["a Manager", false, LEVEL_MANAGE, true, "", [], true, null],
    ["an Editor", false, LEVEL_EDIT, true, "", [], false, null],
    ["a project with a mandate", true, LEVEL_EDIT, true, "Ship the board.", [], false, null],
    [
      "a Manager with a team",
      false,
      LEVEL_MANAGE,
      true,
      "",
      [{ id: "builder", name: "Builder" }],
      false,
      "missing",
    ],
    ["a project without the beta", true, LEVEL_EDIT, false, "", [], false, "missing"],
    ["a project without a mandate field", true, LEVEL_EDIT, false, undefined, [], false, null],
    ["a project with a null mandate", true, LEVEL_EDIT, false, null, [], false, null],
    ["a Manager without the beta", false, LEVEL_MANAGE, false, " \n ", [], false, "missing"],
    [
      "a project with a mandate proposal waiting",
      true,
      LEVEL_EDIT,
      true,
      "",
      [],
      false,
      "proposal",
    ],
    ["a Manager with a proposal", false, LEVEL_MANAGE, true, "", [], false, "proposal"],
    ["a Manager with two proposals", false, LEVEL_MANAGE, true, "", [], false, "proposal"],
    [
      "a Manager with a mandate and proposal",
      false,
      LEVEL_MANAGE,
      true,
      "Ship the board.",
      [],
      false,
      "proposal",
    ],
    ["a reader with a proposal", false, LEVEL_READ, true, "", [], false, null],
    ["a reader without the beta", false, LEVEL_READ, false, "", [], false, null],
  ] as const)(
    "shows setup or a mandate notice to %s according to access and project state",
    async (_case, owned, level, betaAvailable, mandate, roles, shown, notice) => {
      const roster = serveRoster(...roles);
      const proposal = {
        id: "p1",
        text: "Ship daily.",
        source_session_id: "lead-1",
        updated_at: 1,
      };
      const proposals = _case.includes("two proposals")
        ? [proposal, { id: "p2", text: "Ship weekly.", source_session_id: "lead-2", updated_at: 2 }]
        : _case.includes("proposal")
          ? [proposal]
          : [];
      serve({
        owned,
        level,
        betaAvailable,
        extraSettings: () => ({ mandate }),
        override: (method, path) => {
          if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/factory/mandate-proposals`)
            return [200, { items: proposals, next_cursor: null }];
          return roster(method, path);
        },
      });
      renderHome(true);

      // The Lead's rail button means the roster has loaded.
      await screen.findByRole("button", { name: "Lead chat" });
      await waitFor(() =>
        expect(screen.queryByRole("button", { name: "Set up my project" }) !== null).toBe(shown),
      );
      if (notice === null) {
        expect(screen.queryByRole("note", { name: "Project mandate" })).toBeNull();
        return;
      }
      const banner = await screen.findByRole("note", { name: "Project mandate" });
      expect(banner).toHaveTextContent(
        notice === "proposal"
          ? proposals.length === 2
            ? "2 mandate proposals are waiting."
            : "A mandate proposal is waiting."
          : "No mandate yet. The team has no instructions.",
      );
      expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
      fireEvent.click(
        within(banner).getByRole("button", {
          name: notice === "proposal" ? "Review" : "Write a mandate",
        }),
      );
      const dialog = await screen.findByRole("dialog", { name: "Mandate" });
      expect(await within(dialog).findByRole("textbox", { name: "Mandate" })).toBeEnabled();
      if (notice === "proposal") {
        const [listed] = await within(dialog).findAllByRole("group", { name: "Proposed mandate" });
        expect(listed).toHaveTextContent(/Ship (daily|weekly)\./);
        expect(within(listed).getByRole("button", { name: "Accept" })).toBeEnabled();
      }
    },
  );

  const BRIEF = "Triage support escalations.\nAsk me for the repos.";

  // A native terminal gets the text in its own skill syntax, which it reads itself.
  it.each([
    ["a skill invocation when the session offers it", ["setup-project"], "claude-sdk", "skill", ""],
    ["the text when the session doesn't offer it yet", [], "claude-sdk", "/setup-project", ""],
    ["Claude Code's command", ["setup-project"], "claude-native", "/setup-project", ""],
    ["Codex's skill mention", ["setup-project"], "codex-native", "$setup-project", ""],
    ["Pi's skill command", ["setup-project"], "pi-native", "/skill:setup-project", ""],
    ["a queued brief as the skill's args", ["setup-project"], "claude-sdk", "skill", BRIEF],
    ["a queued brief after Claude Code's command", [], "claude-native", "/setup-project", BRIEF],
    ["a queued brief after Codex's skill mention", [], "codex-native", "$setup-project", BRIEF],
    ["a queued brief after Pi's skill command", [], "pi-native", "/skill:setup-project", BRIEF],
  ] as const)("sends %s and opens the Lead's chat", async (_case, skills, harness, sent, brief) => {
    const roster = serveRoster();
    const leadChat = serveLeadChat([...skills], harness);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => roster(method, path) ?? leadChat(method, path),
    });
    // With no session named, the brief waits for the click.
    if (brief) queueProjectSetup(PROJECT_ID, { leadSessionId: null, brief: ` ${brief} ` });
    renderHome(true);

    fireEvent.click(await screen.findByRole("button", { name: "Set up my project" }));
    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    const pinned = {
      pinnedConversationId: "lead-1",
      onError: expect.any(Function),
      onDenied: expect.any(Function),
    };
    if (sent === "skill") {
      await waitFor(() =>
        expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith(
          "setup-project",
          brief,
          "agent-lead",
          pinned,
        ),
      );
      expect(send).not.toHaveBeenCalled();
    } else {
      const text = brief ? `${sent} ${brief}` : sent;
      await waitFor(() =>
        // Not the composer's own message, so its retry state stays as it is.
        expect(send).toHaveBeenCalledExactlyOnceWith(text, "agent-lead", undefined, {
          ...pinned,
          external: true,
          onError: expect.any(Function),
        }),
      );
      expect(sendSlashCommand).not.toHaveBeenCalled();
    }
    // The prompt has done its job, so it doesn't offer a second run.
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
  });

  it("keeps the prompt and sends nothing when the Lead can't start", async () => {
    const error = vi.spyOn(toast, "error");
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) =>
        method === "POST" && path === `/v1/projects/${PROJECT_ID}/identities/orchestrator/session`
          ? [
              409,
              {
                error: {
                  code: "factory_role_agent_required",
                  message: "Connect a host to start the Lead",
                },
              },
            ]
          : serveLeadSession(null)(method, path),
    });
    renderHome(true);

    fireEvent.click(await screen.findByRole("button", { name: "Set up my project" }));
    expect(await screen.findByRole("tabpanel", { name: "Team" })).toBeVisible();
    expect(error).toHaveBeenCalledWith("Connect a host to start the Lead", expect.anything());
    await waitFor(() =>
      expect(screen.getByRole("button", { name: /Set up my project/ })).toBeEnabled(),
    );
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it.each([
    ["the Lead's session can't be read", 500, 200],
    ["its skills can't be read", 200, 500],
  ] as const)(
    "says so and lets the viewer retry with the brief when %s",
    async (_case, sessionStatus, skillsStatus) => {
      const error = vi.spyOn(toast, "error");
      const roster = serveRoster();
      const leadChat = serveLeadChat(["setup-project"]);
      let failing = true;
      serve({
        mandate: "",
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: true,
        override: (method, path) => {
          if (failing && path === "/v1/sessions/lead-1" && sessionStatus !== 200)
            return [sessionStatus, { error: { code: "internal", message: "Unavailable" } }];
          if (failing && path === "/v1/skills" && skillsStatus !== 200)
            return [skillsStatus, { error: { code: "internal", message: "Unavailable" } }];
          return roster(method, path) ?? leadChat(method, path);
        },
      });
      conversationRegistry.acquire("lead-1");
      queueProjectSetup(PROJECT_ID, { leadSessionId: null, brief: BRIEF });
      renderHome(true);

      fireEvent.click(await screen.findByRole("button", { name: "Set up my project" }));
      await waitFor(() =>
        expect(error).toHaveBeenCalledWith("Couldn’t send /setup-project to the Lead. Try again."),
      );
      const retry = await screen.findByRole("button", { name: /Set up my project/ });
      await waitFor(() => expect(retry).toBeEnabled());
      // A failed read never falls back to sending the command as text.
      expect(send).not.toHaveBeenCalled();
      expect(sendSlashCommand).not.toHaveBeenCalled();

      // The failed attempt kept the brief, so the retry sends it.
      failing = false;
      fireEvent.click(screen.getByRole("button", { name: "Set up my project" }));
      await waitFor(() =>
        expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith(
          "setup-project",
          BRIEF,
          "agent-lead",
          {
            pinnedConversationId: "lead-1",
            onError: expect.any(Function),
            onDenied: expect.any(Function),
          },
        ),
      );
    },
  );

  it("sends a brief queued with the Lead's session once the board opens, and only once", async () => {
    const roster = serveRoster();
    const leadChat = serveLeadChat(["setup-project"]);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => roster(method, path) ?? leadChat(method, path),
    });
    // Queued before the project page opens, as a caller that just created the project does.
    queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: BRIEF });
    renderHome(true, undefined, { reactStrictMode: true });

    await waitFor(() =>
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith(
        "setup-project",
        BRIEF,
        "agent-lead",
        {
          pinnedConversationId: "lead-1",
          onError: expect.any(Function),
          onDenied: expect.any(Function),
        },
      ),
    );
    // Opening the project again sends nothing more and offers no second run, even with a
    // second brief queued.
    cleanup();
    queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: "Another brief." });
    renderHome(true);
    await screen.findByRole("button", { name: "Lead chat" });
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
    // A second send would go out once the Lead's session and skills load, as the first did.
    await expect(
      waitFor(() => expect(sendSlashCommand).toHaveBeenCalledTimes(2)),
    ).rejects.toThrow();
    expect(sendSlashCommand).toHaveBeenCalledOnce();
    expect(send).not.toHaveBeenCalled();
  });

  const STARTING = "Starting your project’s Lead…";
  // The toast for a send that may have run and failed with "Unavailable".
  const UNCONFIRMED = [
    "Couldn’t confirm the Lead got /setup-project.",
    {
      description: "Unavailable. If the Lead doesn’t reply soon, send /setup-project in its chat.",
    },
  ] as const;

  it.each([
    ["the brief shows in its chat", 200],
    ["the send fails", 500],
  ] as const)(
    "shows the Lead starting in its empty chat while a brief is queued, until %s",
    async (_case, sessionStatus) => {
      const error = vi.spyOn(toast, "error");
      const roster = serveRoster();
      const leadChat = serveLeadChat(["setup-project"]);
      // The Lead's session reads as started only once the test answers.
      const sessionReads: ((reply: Reply) => void)[] = [];
      serve({
        mandate: "",
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: true,
        override: (method, path) =>
          path === "/v1/sessions/lead-1"
            ? new Promise<Reply>((resolve) => {
                sessionReads.push(resolve);
              })
            : (roster(method, path) ?? leadChat(method, path)),
      });
      renderHome(true, "/projects/Payments?session=lead-1");

      const panel = await screen.findByTestId("project-session-panel");
      await screen.findByRole("button", { name: "Lead chat" });
      // With nothing queued, the empty chat is as it was.
      expect(within(panel).queryByText(STARTING)).toBeNull();

      act(() => queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: BRIEF }));
      expect(within(panel).getByRole("status")).toHaveTextContent(STARTING);
      await waitFor(() => expect(sessionReads.length).toBeGreaterThan(0));
      const reply: Reply =
        sessionStatus === 200
          ? leadChat("GET", "/v1/sessions/lead-1")!
          : [500, { error: { code: "internal", message: "Unavailable" } }];
      await act(async () => sessionReads.forEach((answer) => answer(reply)));

      await waitFor(() => expect(within(panel).queryByText(STARTING)).toBeNull());
      if (sessionStatus === 200) {
        expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith(
          "setup-project",
          BRIEF,
          "agent-lead",
          {
            pinnedConversationId: "lead-1",
            onError: expect.any(Function),
            onDenied: expect.any(Function),
          },
        );
        expect(error).not.toHaveBeenCalled();
      } else {
        expect(error).toHaveBeenCalledWith("Couldn’t send /setup-project to the Lead. Try again.");
        expect(sendSlashCommand).not.toHaveBeenCalled();
      }
    },
  );

  it("keeps the Lead starting after the brief goes out to a chat not yet live, until it shows there", async () => {
    const error = vi.spyOn(toast, "error");
    const roster = serveRoster();
    const leadChat = serveLeadChat(["setup-project"]);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => roster(method, path) ?? leadChat(method, path),
    });
    // The send stays open, its echo held back, until the test answers.
    let liveAtSend = false;
    let answer = () => {};
    sendSlashCommand.mockImplementationOnce((_name, _args, _agentId, opts) => {
      liveAtSend = conversationRegistry.has(opts?.pinnedConversationId ?? "");
      return new Promise<void>((resolve) => {
        answer = resolve;
      });
    });
    queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: BRIEF });
    renderHome(true, "/projects/Payments?session=lead-1");

    const panel = await screen.findByTestId("project-session-panel");
    await waitFor(() => expect(sendSlashCommand).toHaveBeenCalledOnce());
    // The chat went live first, so the store's own echo had somewhere to land.
    expect(liveAtSend).toBe(true);
    expect(within(panel).getByRole("status")).toHaveTextContent(STARTING);

    act(() => echo(`/setup-project ${BRIEF}`, "lead-1"));
    expect(within(panel).queryByText(STARTING)).toBeNull();
    await act(async () => answer());
    expect(error).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
  });

  it.each([
    ["the runner never got it", true],
    ["it may have run", false],
    ["it went out", undefined],
  ] as const)(
    "ends the Lead starting when a sent brief never shows in its chat and %s",
    async (_case, refused) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const error = vi.spyOn(toast, "error");
      const roster = serveRoster();
      const leadChat = serveLeadChat([], "claude-native");
      serve({
        mandate: "",
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: true,
        override: (method, path) => roster(method, path) ?? leadChat(method, path),
      });
      send.mockImplementationOnce(async (_text, _agentId, _files, opts) => {
        if (refused !== undefined) opts?.onError?.("Unavailable", refused);
      });
      queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: BRIEF });
      renderHome(true, "/projects/Payments?session=lead-1");

      const panel = await screen.findByTestId("project-session-panel");
      await waitFor(() => expect(send).toHaveBeenCalledOnce());
      if (refused) {
        // Nothing ran, so once the chat's empty history loads, the prompt is back for another click.
        act(() => conversationRegistry.peek("lead-1")?.setState({ loadingConversation: false }));
        const back = await screen.findByRole("region", { name: "Set up this project" });
        expect(within(back).getByRole("button", { name: "Set up my project" })).toBeEnabled();
        expect(error).toHaveBeenCalledWith("Couldn’t send /setup-project to the Lead. Try again.");
        expect(within(panel).queryByText(STARTING)).toBeNull();
        return;
      }
      // A retry could run the command twice, so neither case offers one.
      if (refused === false) {
        await waitFor(() => expect(error).toHaveBeenCalledWith(...UNCONFIRMED));
      } else {
        expect(within(panel).getByRole("status")).toHaveTextContent(STARTING);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(SETUP_SEND_WAIT_MS + 1);
        });
        expect(error).not.toHaveBeenCalled();
      }
      expect(within(panel).queryByText(STARTING)).toBeNull();
      act(() => conversationRegistry.peek("lead-1")?.setState({ loadingConversation: false }));
      expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
      // Nothing holds the chat the sender opened, so the stream budget can reclaim it.
      expect(conversationRegistry.evictLruEvictable()).toBe("lead-1");
    },
  );

  it("brings the brief back for another try when the runner refuses it after its echo shows", async () => {
    const roster = serveRoster();
    const leadChat = serveLeadChat([], "claude-native");
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => roster(method, path) ?? leadChat(method, path),
    });
    // As the store does: the echo shows, then the refusal rolls it back.
    let refuse = () => {};
    send.mockImplementationOnce((text, _agentId, _files, opts) => {
      echo(text, opts?.pinnedConversationId);
      return new Promise<void>((resolve) => {
        refuse = () => {
          conversationRegistry.peek("lead-1")?.setState({ pendingUserMessages: [] });
          opts?.onError?.("Unavailable", true);
          resolve();
        };
      });
    });
    queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: BRIEF });
    renderHome(true, "/projects/Payments?session=lead-1");

    const panel = await screen.findByTestId("project-session-panel");
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(send.mock.calls[0][0]).toContain(BRIEF);
    // The echo ends the wait, which clears the brief the run kept.
    await waitFor(() => expect(within(panel).queryByText(STARTING)).toBeNull());
    await act(async () => refuse());
    act(() => conversationRegistry.peek("lead-1")?.setState({ loadingConversation: false }));
    const back = await screen.findByRole("region", { name: "Set up this project" });
    fireEvent.click(within(back).getByRole("button", { name: "Set up my project" }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
    expect(send.mock.calls[1][0]).toBe(send.mock.calls[0][0]);
  });

  it("sends a queued brief once when the board closes and reopens while its chat goes live", async () => {
    const roster = serveRoster();
    const leadChat = serveLeadChat(["setup-project"]);
    // The sender waits for the Lead's chat to load, and its first page waits until the test answers.
    const held: (() => void)[] = [];
    let holding = true;
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) =>
        holding && path.startsWith("/v1/sessions/lead-1/items")
          ? new Promise<undefined>((resolve) => {
              held.push(() => resolve(undefined));
            })
          : (roster(method, path) ?? leadChat(method, path)),
    });
    // The chat loads through the store's client, which this test gives it.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(client);
    queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: BRIEF });
    renderHome(true, undefined, { client });

    await waitFor(() => expect(held.length).toBeGreaterThan(0));
    cleanup();
    holding = false;
    await act(async () => held.forEach((answer) => answer()));
    // The closed board's sender sends nothing; the reopened one sends the brief, once.
    expect(sendSlashCommand).not.toHaveBeenCalled();
    renderHome(true, undefined, { client });
    await waitFor(() =>
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith(
        "setup-project",
        BRIEF,
        "agent-lead",
        {
          pinnedConversationId: "lead-1",
          onError: expect.any(Function),
          onDenied: expect.any(Function),
        },
      ),
    );
    await expect(
      waitFor(() => expect(sendSlashCommand).toHaveBeenCalledTimes(2)),
    ).rejects.toThrow();
  });

  it("tells the owner when the greeting's team setup may not have reached the Lead", async () => {
    const error = vi.spyOn(toast, "error");
    const roster = serveRoster();
    const leadChat = serveLeadChat([], "claude-native");
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_MANAGE,
      betaAvailable: true,
      override: (method, path) => roster(method, path) ?? leadChat(method, path),
    });
    conversationRegistry.acquire("lead-1");
    renderHome(true, "/c/lead-1", {
      fullSession: (
        <FactorySessionIdentity sessionId="lead-1" canGreetOwner>
          Empty chat
        </FactorySessionIdentity>
      ),
    });
    send.mockImplementationOnce(async (_text, _agentId, _files, opts) =>
      opts?.onError?.("Unavailable", false),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Help me set up my team" }));
    await waitFor(() => expect(error).toHaveBeenCalledWith(...UNCONFIRMED));
    expect(send).toHaveBeenCalledOnce();
  });

  it.each([
    ["above the board", 200, "/projects/Payments"],
    ["above the board", 500, "/projects/Payments"],
    ["in the Lead's chat", 200, "/projects/Payments?session=lead-1"],
    ["in the Lead's chat", 500, "/projects/Payments?session=lead-1"],
  ] as const)(
    "hides the prompt %s while a brief is queued, until the send answers %i",
    async (_placement, sessionStatus, route) => {
      const error = vi.spyOn(toast, "error");
      const roster = serveRoster();
      const leadChat = serveLeadChat(["setup-project"]);
      const sessionReads: ((reply: Reply) => void)[] = [];
      serve({
        mandate: "",
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: true,
        override: (method, path) =>
          path === "/v1/sessions/lead-1"
            ? new Promise<Reply>((resolve) => {
                sessionReads.push(resolve);
              })
            : (roster(method, path) ?? leadChat(method, path)),
      });
      conversationRegistry.acquire("lead-1");
      renderHome(true, route);

      // With nothing queued, the prompt is as it was.
      const prompt = await screen.findByRole("region", { name: "Set up this project" });
      expect(within(prompt).getByRole("button", { name: "Set up my project" })).toBeEnabled();

      act(() => queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: BRIEF }));
      expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
      await waitFor(() => expect(sessionReads.length).toBeGreaterThan(0));
      const reply: Reply =
        sessionStatus === 200
          ? leadChat("GET", "/v1/sessions/lead-1")!
          : [500, { error: { code: "internal", message: "Unavailable" } }];
      await act(async () => sessionReads.forEach((answer) => answer(reply)));

      if (sessionStatus === 200) {
        await waitFor(() => expect(sendSlashCommand).toHaveBeenCalledOnce());
        expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
      } else {
        // A failed send brings the prompt back beside its toast, ready for another click.
        const back = await screen.findByRole("region", { name: "Set up this project" });
        expect(within(back).getByRole("button", { name: "Set up my project" })).toBeEnabled();
        expect(error).toHaveBeenCalledWith("Couldn’t send /setup-project to the Lead. Try again.");
        expect(sendSlashCommand).not.toHaveBeenCalled();
      }
    },
  );

  it("shows no starting status to a viewer who can't run setup, even with a brief queued", async () => {
    serve({
      mandate: "",
      owned: false,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: serveRoster(),
    });
    // No sender runs for this viewer, so nothing would ever clear it.
    queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: BRIEF });
    renderHome(true, "/projects/Payments?session=lead-1");

    const panel = await screen.findByTestId("project-session-panel");
    await screen.findByRole("button", { name: "Lead chat" });
    expect(within(panel).queryByText(STARTING)).toBeNull();
  });

  it("holds a brief queued again without a session for the click, then sends only it", async () => {
    const roster = serveRoster();
    const leadChat = serveLeadChat(["setup-project"]);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => roster(method, path) ?? leadChat(method, path),
    });
    queueProjectSetup(PROJECT_ID, { leadSessionId: "lead-1", brief: "First brief." });
    queueProjectSetup(PROJECT_ID, { leadSessionId: null, brief: BRIEF });
    renderHome(true);

    // Not busy sending: the second call dropped the first one's session.
    const setUp = await screen.findByRole("button", { name: "Set up my project" });
    expect(setUp).toBeEnabled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
    fireEvent.click(setUp);
    await waitFor(() =>
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith(
        "setup-project",
        BRIEF,
        "agent-lead",
        {
          pinnedConversationId: "lead-1",
          onError: expect.any(Function),
          onDenied: expect.any(Function),
        },
      ),
    );
    expect(send).not.toHaveBeenCalled();
  });

  it("still sends after the viewer opens another view while the Lead starts", async () => {
    let leadSession: string | null = null;
    let finishStart: (() => void) | undefined;
    const leadChat = serveLeadChat(["setup-project"]);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => {
        if (
          method === "POST" &&
          path === `/v1/projects/${PROJECT_ID}/identities/orchestrator/session`
        )
          return new Promise<Reply>((resolve) => {
            finishStart = () => {
              leadSession = "lead-1";
              resolve([200, { session_id: "lead-1", started: true }]);
            };
          });
        return serveLeadSession(leadSession)(method, path) ?? leadChat(method, path);
      },
    });
    renderHome(true);

    fireEvent.click(await screen.findByRole("button", { name: "Set up my project" }));
    await waitFor(() => expect(finishStart).toBeTypeOf("function"));
    fireEvent.click(screen.getByRole("link", { name: "Config" }));
    await act(async () => finishStart!());

    await waitFor(() =>
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith("setup-project", "", "agent-lead", {
        pinnedConversationId: "lead-1",
        onError: expect.any(Function),
        onDenied: expect.any(Function),
      }),
    );
    // The view the viewer chose stays; the Lead's chat doesn't replace it.
    expect(screen.getByTestId("location")).toHaveTextContent("tab=rules");
    expect(screen.getByTestId("location")).not.toHaveTextContent("lead=open");
    expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull();
  });

  it("sends to the session a fresh roster read names, not a replaced one cached earlier", async () => {
    let leadSession: string | null = null;
    let starts = 0;
    const leadChat = serveLeadChat(["setup-project"]);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => {
        if (
          method === "POST" &&
          path === `/v1/projects/${PROJECT_ID}/identities/orchestrator/session`
        ) {
          starts += 1;
          leadSession = "lead-1";
          return [200, { identity_id: "orchestrator", session_id: "lead-1", created: true }];
        }
        return serveLeadSession(leadSession)(method, path) ?? leadChat(method, path);
      },
    });
    // The board read the roster while the Lead's old session still existed.
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 60_000 } },
    });
    const cached = serveLeadSession("lead-old")("GET", `/v1/projects/${PROJECT_ID}/identities`)!;
    client.setQueryData(factoryKeys.identities(PROJECT_ID), cached[1]);
    renderHome(true, "/projects/Payments", { client });

    fireEvent.click(await screen.findByRole("button", { name: "Set up my project" }));
    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    await waitFor(() =>
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith("setup-project", "", "agent-lead", {
        pinnedConversationId: "lead-1",
        onError: expect.any(Function),
        onDenied: expect.any(Function),
      }),
    );
    expect(starts).toBe(1);
    expect(screen.getByTestId("location")).toHaveTextContent("session=lead-1");
  });

  it("moves into the Lead's chat while it's open, and sends from there", async () => {
    const roster = serveRoster();
    const leadChat = serveLeadChat(["setup-project"]);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => roster(method, path) ?? leadChat(method, path),
    });
    // The Lead's chat has loaded an empty transcript, as a new project's does.
    conversationRegistry.acquire("lead-1");
    renderHome(true, "/projects/Payments?session=lead-1");

    const leadChatPanel = await screen.findByTestId("project-session-panel");
    const prompt = await within(leadChatPanel).findByRole("region", {
      name: "Set up this project",
    });
    // One prompt at a time: the board's moved into the chat.
    expect(screen.getAllByRole("region", { name: "Set up this project" })).toHaveLength(1);
    fireEvent.click(within(prompt).getByRole("button", { name: "Set up my project" }));

    await waitFor(() =>
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith("setup-project", "", "agent-lead", {
        pinnedConversationId: "lead-1",
        onError: expect.any(Function),
        onDenied: expect.any(Function),
      }),
    );
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
    // Sent once, it doesn't come back above the board when the chat closes.
    fireEvent.click(screen.getByRole("button", { name: "Lead chat" }));
    await waitFor(() => expect(screen.queryByTestId("project-session-panel")).toBeNull());
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
    expect(await screen.findByRole("region", { name: "Project setup" })).toHaveTextContent(
      "Setup in progress in the Lead’s chat.",
    );
    expect(screen.queryByRole("note", { name: "Project mandate" })).toBeNull();
  });

  it.each([
    { state: "setup has gone out with no mandate", step: "send", button: null },
    { state: "a proposal arrives during setup", step: "propose", button: "Review" },
    { state: "the prompt goes without setup running", step: "add role", button: "Write a mandate" },
    { state: "the Lead's session ends during setup", step: "end", button: "Write a mandate" },
    { state: "another session replaces the Lead's", step: "replace", button: "Write a mandate" },
  ] as const)("shows the right prompt above the board once $state", async ({ step, button }) => {
    let proposals: Record<string, unknown>[] = [];
    let roles: Record<string, unknown>[] = [];
    // The Lead as the roster lists it once setup has gone out, for rows that change its session.
    let lead: Record<string, unknown> | null = null;
    const leadChat = serveLeadChat(["setup-project"]);
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => {
        if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/factory/mandate-proposals`)
          return [200, { items: proposals, next_cursor: null }];
        if (lead !== null && path === `/v1/projects/${PROJECT_ID}/identities`)
          return [
            200,
            {
              object: "list",
              data: [rosterIdentity(lead)],
              next_cursor: null,
              router_identity_id: null,
            },
          ];
        return serveRoster(...roles)(method, path) ?? leadChat(method, path);
      },
    });
    const client = renderHome(true);

    const setUp = await screen.findByRole("button", { name: "Set up my project" });
    if (step === "add role") {
      // The team grows outside setup, so the prompt goes with no run ever sent.
      roles = [{ id: "builder", name: "Builder" }];
      await act(() => client.invalidateQueries({ queryKey: factoryKeys.identities(PROJECT_ID) }));
    } else {
      fireEvent.click(setUp);
      await waitFor(() => expect(sendSlashCommand).toHaveBeenCalledOnce());
      expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
      expect(await screen.findByRole("region", { name: "Project setup" })).toHaveTextContent(
        "Setup in progress in the Lead’s chat.",
      );
      if (step === "propose") {
        proposals = [{ id: "p1", text: "Ship daily.", source_session_id: "lead-1", updated_at: 1 }];
        await act(() =>
          client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) }),
        );
      }
      if (step === "end" || step === "replace") {
        // The run's session is no longer the Lead's live one.
        lead = {
          id: "orchestrator",
          name: "Lead",
          is_lead: true,
          router: true,
          ...(step === "end"
            ? { active_session_id: "lead-1", active_session: null }
            : { active_session_id: "lead-2" }),
        };
        await act(() => client.invalidateQueries({ queryKey: factoryKeys.identities(PROJECT_ID) }));
      }
    }
    if (button === null) {
      expect(screen.queryByRole("note", { name: "Project mandate" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Write a mandate" })).toBeNull();
      return;
    }
    const banner = await screen.findByRole("note", { name: "Project mandate" });
    expect(within(banner).getByRole("button", { name: button })).toBeEnabled();
    expect(screen.queryByRole("region", { name: "Project setup" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
  });

  it.each([
    [
      "policy denies the skill",
      ["setup-project"],
      200,
      { queued: false, denied: true },
      { type: "slash_command", data: { name: "setup-project", arguments: BRIEF } },
    ],
    [
      "policy denies the text",
      [],
      200,
      { queued: false, denied: true },
      {
        type: "message",
        data: { content: [{ type: "input_text", text: `/setup-project ${BRIEF}` }] },
      },
    ],
    [
      // A coded 4xx comes before the server forwards the command, so the runner never got it.
      "a coded 400 refuses the skill",
      ["setup-project"],
      400,
      { error: { code: "skill_not_found", message: "Skill setup-project is not available" } },
      { type: "slash_command", data: { name: "setup-project", arguments: BRIEF } },
    ],
  ] as const)(
    "ends the run and offers setup again with its brief when %s",
    async (_case, skills, status, answer, body) => {
      const error = vi.spyOn(toast, "error");
      const roster = serveRoster();
      const leadChat = serveLeadChat([...skills]);
      const eventsPath = "/v1/sessions/lead-1/events";
      const recorded = serve({
        mandate: "",
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: true,
        override: (method, path) =>
          method === "POST" && path === eventsPath
            ? [status, answer]
            : (roster(method, path) ?? leadChat(method, path)),
      });
      // The real store sends, to a Lead chat whose stream is already live.
      useChatStore.setState({ send: chat.send, sendSlashCommand: chat.sendSlashCommand });
      conversationRegistry.acquire("lead-1").setState({ abortController: new AbortController() });
      queueProjectSetup(PROJECT_ID, { leadSessionId: null, brief: BRIEF });
      renderHome(true);

      fireEvent.click(await screen.findByRole("button", { name: "Set up my project" }));
      // The prompt comes back in the Lead's chat once that opens beside the board.
      const panel = await screen.findByTestId("project-session-panel");
      await waitFor(() =>
        expect(error).toHaveBeenCalledWith("Couldn’t send /setup-project to the Lead. Try again."),
      );
      const back = await within(panel).findByRole("region", { name: "Set up this project" });
      expect(screen.queryByRole("region", { name: "Project setup" })).toBeNull();
      // The retry sends the brief again.
      fireEvent.click(within(back).getByRole("button", { name: "Set up my project" }));
      const posts = () =>
        recorded.filter(({ method, path }) => method === "POST" && path === eventsPath);
      await waitFor(() => expect(posts()).toHaveLength(2));
      for (const post of posts()) expect(post.body).toMatchObject(body);
    },
  );

  it.each([
    ["a project with a mandate", "Ship the board.", []],
    ["a project with a mandate proposal waiting", "", [{ id: "p1", text: "Ship daily." }]],
  ] as const)("passes the Lead's chat no notice for %s", async (_case, mandate, proposals) => {
    const roster = serveRoster();
    serve({
      mandate,
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) =>
        method === "GET" && path === `/v1/projects/${PROJECT_ID}/factory/mandate-proposals`
          ? [
              200,
              {
                items: proposals.map((item) => ({
                  ...item,
                  source_session_id: null,
                  updated_at: 1,
                })),
                next_cursor: null,
              },
            ]
          : roster(method, path),
    });
    renderHome(true, "/projects/Payments?session=lead-1");

    expect(await screen.findByTestId("project-session-panel")).toBeVisible();
    // A notice that would render nothing still takes the panel's space, so none is passed.
    await waitFor(() => expect(screen.queryByTestId("project-session-panel-notice")).toBeNull());
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
  });

  it.each([
    ["still loading its history", { loadingConversation: true }],
    [
      "already holding messages",
      {
        blocks: [
          {
            type: "text_done",
            ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "r1", itemId: "i1" },
            fullText: "Let's set up Payments.",
            hasCodeBlocks: false,
          },
        ],
      },
    ],
  ] as const)("keeps the Lead's chat clear while its transcript is %s", async (_case, state) => {
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: serveRoster(),
    });
    conversationRegistry.acquire("lead-1").setState(state as never);
    renderHome(true, "/projects/Payments?session=lead-1");

    expect(await screen.findByTestId("project-session-panel")).toBeVisible();
    await screen.findByRole("button", { name: "Lead chat" });
    // An ongoing setup gets no prompt above it, and none moves back to the board meanwhile.
    expect(screen.queryByTestId("project-session-panel-notice")).toBeNull();
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
  });

  it("shows above the board again once the viewer closes the Lead's chat unsent", async () => {
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: serveRoster(),
    });
    conversationRegistry.acquire("lead-1");
    renderHome(true, "/projects/Payments?session=lead-1");

    const leadChatPanel = await screen.findByTestId("project-session-panel");
    await within(leadChatPanel).findByRole("region", { name: "Set up this project" });
    fireEvent.click(screen.getByRole("button", { name: "Lead chat" }));
    await waitFor(() => expect(screen.queryByTestId("project-session-panel")).toBeNull());
    expect(screen.getByRole("region", { name: "Set up this project" })).toBeVisible();
  });

  it.each([
    { pending: "proposals", label: "the proposals have" },
    { pending: "roster", label: "the roster has" },
  ])("holds notices back until $label loaded", async ({ pending }) => {
    let finishRead: (() => void) | undefined;
    const roster = serveRoster();
    const proposalsPath = `/v1/projects/${PROJECT_ID}/factory/mandate-proposals`;
    const rosterPath = `/v1/projects/${PROJECT_ID}/identities`;
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => {
        const response: Reply | undefined =
          path === proposalsPath ? [200, { items: [], next_cursor: null }] : roster(method, path);
        if (method === "GET" && path === (pending === "proposals" ? proposalsPath : rosterPath)) {
          return new Promise<Reply>((resolve) => {
            finishRead = () => resolve(response!);
          });
        }
        return response;
      },
    });
    renderHome(true);

    await screen.findByRole("region", { name: "Open" });
    await waitFor(() => expect(finishRead).toBeTypeOf("function"));
    // Setup may still be available, so the missing-mandate notice must wait too.
    expect(screen.queryByRole("button", { name: "Set up my project" })).toBeNull();
    expect(screen.queryByRole("note", { name: "Project mandate" })).toBeNull();
    await act(async () => finishRead!());
    expect(await screen.findByRole("button", { name: "Set up my project" })).toBeEnabled();
    expect(screen.queryByRole("note", { name: "Project mandate" })).toBeNull();
  });

  it("holds notices back after a failed roster read, then shows setup once it loads", async () => {
    let rosterDown = true;
    const roster = serveRoster();
    const proposalsPath = `/v1/projects/${PROJECT_ID}/factory/mandate-proposals`;
    const rosterPath = `/v1/projects/${PROJECT_ID}/identities`;
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => {
        if (path === proposalsPath) return [200, { items: [], next_cursor: null }];
        if (method === "GET" && path === rosterPath && rosterDown)
          return [503, { detail: "Unavailable" }];
        return roster(method, path);
      },
    });
    const client = renderHome(true);

    await screen.findByRole("region", { name: "Open" });
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.identities(PROJECT_ID))?.status).toBe("error"),
    );
    expect(screen.queryByRole("note", { name: "Project mandate" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Set up my project" })).toBeNull();
    rosterDown = false;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.identities(PROJECT_ID) });
    });
    expect(await screen.findByRole("button", { name: "Set up my project" })).toBeEnabled();
    expect(screen.queryByRole("note", { name: "Project mandate" })).toBeNull();
  });

  it("says why the Lead didn't start even after the viewer opened another view", async () => {
    const error = vi.spyOn(toast, "error");
    let failStart: (() => void) | undefined;
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => {
        if (
          method === "POST" &&
          path === `/v1/projects/${PROJECT_ID}/identities/orchestrator/session`
        )
          return new Promise<Reply>((resolve) => {
            failStart = () =>
              resolve([
                409,
                {
                  error: {
                    code: "factory_role_agent_required",
                    message: "Connect a host to start the Lead",
                  },
                },
              ]);
          });
        return serveLeadSession(null)(method, path);
      },
    });
    renderHome(true);

    fireEvent.click(await screen.findByRole("button", { name: "Set up my project" }));
    await waitFor(() => expect(failStart).toBeTypeOf("function"));
    fireEvent.click(screen.getByRole("link", { name: "Config" }));
    await act(async () => failStart!());

    await waitFor(() =>
      expect(error).toHaveBeenCalledWith("Connect a host to start the Lead", expect.anything()),
    );
    // The view the viewer chose stays; Team doesn't open over it.
    expect(screen.getByTestId("location")).toHaveTextContent("tab=rules");
    expect(screen.getByTestId("location")).not.toHaveTextContent("tool=team");
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it("starts a Lead with no session first, then sends to it", async () => {
    let leadSession: string | null = null;
    let finishStart: (() => void) | undefined;
    const leadChat = serveLeadChat(["setup-project"]);
    // The started Lead's session reads only once the test answers.
    const sessionReads: ((reply: Reply) => void)[] = [];
    serve({
      mandate: "",
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (method, path) => {
        if (
          method === "POST" &&
          path === `/v1/projects/${PROJECT_ID}/identities/orchestrator/session`
        )
          return new Promise<Reply>((resolve) => {
            finishStart = () => {
              leadSession = "lead-1";
              resolve([200, { session_id: "lead-1", started: true }]);
            };
          });
        if (path === "/v1/sessions/lead-1")
          return new Promise<Reply>((resolve) => {
            sessionReads.push(resolve);
          });
        return serveLeadSession(leadSession)(method, path) ?? leadChat(method, path);
      },
    });
    // The Lead's chat will open on an empty transcript, as a new project's does.
    conversationRegistry.acquire("lead-1");
    renderHome(true);

    fireEvent.click(await screen.findByRole("button", { name: "Set up my project" }));
    await waitFor(() => expect(finishStart).toBeTypeOf("function"));
    // The button waits on the start rather than dropping the click.
    const button = screen.getByRole("button", { name: /Set up my project/ });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute("aria-busy", "true");
    expect(sendSlashCommand).not.toHaveBeenCalled();
    await act(async () => finishStart!());

    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    await waitFor(() => expect(sessionReads.length).toBeGreaterThan(0));
    // Queued for the started Lead, the prompt hides rather than spinning in its chat.
    expect(screen.queryByRole("region", { name: "Set up this project" })).toBeNull();
    await act(async () =>
      sessionReads.forEach((answer) => answer(leadChat("GET", "/v1/sessions/lead-1")!)),
    );
    await waitFor(() =>
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith("setup-project", "", "agent-lead", {
        pinnedConversationId: "lead-1",
        onError: expect.any(Function),
        onDenied: expect.any(Function),
      }),
    );
  });
});

describe("Factory team session panel", () => {
  describe("remembered panels", () => {
    const storageKey = `omnigent.factoryBoard.sessionPanel.viewer@example.test.${PROJECT_ID}`;
    const ticketStorageKey = `omnigent.factoryBoard.ticketPanel.viewer@example.test.${PROJECT_ID}`;

    beforeEach(() => {
      identity.owner = "viewer@example.test";
    });

    it.each([
      { surface: "ticket", leave: false },
      { surface: "session", leave: false },
      { surface: "ticket", leave: true },
      { surface: "session", leave: true },
    ])(
      "forgets an explicit $surface closed before identity resolves (leave=$leave)",
      async ({ surface, leave }) => {
        vi.resetModules();
        vi.doUnmock("@/lib/identity");
        const { FactoryProjectGate } = await import("./FactoryTicketBoard");
        const { CapabilitiesProvider: StartupCapabilities } =
          await import("@/lib/CapabilitiesContext");
        const { InitialNavigationProvider: StartupNavigation } = await import("@/lib/routing");
        const { resolveIdentity } = await import("@/lib/identity");
        let answerIdentity!: (reply: Reply) => void;
        const identityReply = new Promise<Reply>((resolve) => {
          answerIdentity = resolve;
        });
        const rememberedKey = surface === "ticket" ? ticketStorageKey : storageKey;
        const search = surface === "ticket" ? `ticket=${TICKET_ID}` : "session=lead-1";
        localStorage.setItem(rememberedKey, surface === "ticket" ? search : "lead-1");
        const roster = serveRoster();
        serve({
          owned: true,
          level: LEVEL_EDIT,
          override: (method, path) => (path === "/v1/me" ? identityReply : roster(method, path)),
        });
        render(
          <QueryClientProvider
            client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
          >
            <StartupCapabilities
              info={{
                ...FALLBACK_SERVER_INFO,
                features: { factory: true },
                factory_available: true,
              }}
            >
              <TooltipProvider>
                <MemoryRouter initialEntries={[`/projects/Payments?${search}`]}>
                  <StartupNavigation>
                    <Routes>
                      <Route
                        path="/projects/:projectName"
                        element={
                          <FactoryProjectGate
                            projectName="Payments"
                            searchQuery=""
                            sessionsBoard={null}
                          />
                        }
                      />
                      <Route path="/elsewhere" element={<p>Elsewhere</p>} />
                    </Routes>
                    <LocationProbe />
                  </StartupNavigation>
                </MemoryRouter>
              </TooltipProvider>
            </StartupCapabilities>
          </QueryClientProvider>,
        );
        if (surface === "ticket") {
          const panel = await screen.findByTestId("factory-ticket-panel");
          await within(panel).findByText("It loops after sign-in.");
          fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
        } else {
          await screen.findByRole("complementary", { name: "Lead chat" });
          fireEvent.click(screen.getByRole("button", { name: "Lead chat" }));
        }
        await waitFor(() =>
          expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/),
        );
        expect(localStorage.getItem(rememberedKey)).not.toBeNull();
        if (leave) {
          fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
          await screen.findByText("Elsewhere");
          expect(screen.queryByTestId("factory-ticket-board")).toBeNull();
        }
        await act(async () => {
          answerIdentity([200, { user_id: "viewer@example.test" }]);
          await resolveIdentity();
        });
        if (leave) {
          fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
          await screen.findByTestId("factory-ticket-board");
          await screen.findByRole("button", { name: "Lead chat" });
        }

        await waitFor(() => expect(localStorage.getItem(rememberedKey)).toBeNull());
        expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
      },
    );

    it("reopens the Lead after leaving and returning, without adding history", async () => {
      serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
      renderHome(true);
      fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
      await screen.findByRole("complementary", { name: "Lead chat" });

      fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
      await screen.findByText("Elsewhere");
      expect(localStorage.getItem(storageKey)).toBe("lead-1");
      fireEvent.click(screen.getByRole("link", { name: "Back to project" }));

      expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
      expect(screen.getByTestId("location")).toHaveTextContent("?session=lead-1");
      fireEvent.click(
        within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
      );
      expect(await screen.findByText("Elsewhere")).toBeVisible();
    });

    it.each(["close button", "Lead toggle", "Files tool"])(
      "keeps the panel closed after its %s closes it",
      async (action) => {
        sessionPanel.real = action === "close button";
        serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
        renderHome(true, "/projects/Payments?session=lead-1");
        const panel = await screen.findByRole("complementary", { name: "Lead chat" });
        fireEvent.click(
          action === "Files tool"
            ? screen.getByRole("tab", { name: "Files" })
            : action === "Lead toggle"
              ? screen.getByRole("button", { name: "Lead chat" })
              : within(panel).getByRole("button", { name: "Close panel" }),
        );
        await waitFor(() => expect(screen.queryByTestId("project-session-panel")).toBeNull());
        expect(localStorage.getItem(storageKey)).toBeNull();
        fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
        await screen.findByText("Elsewhere");
        fireEvent.click(screen.getByRole("link", { name: "Back to project" }));

        await screen.findByRole("button", { name: "Lead chat" });
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
      },
    );

    it.each([
      { surface: "ticket", view: "Board" },
      { surface: "session", view: "Board" },
      { surface: "session", view: "Config" },
    ])("lets an explicit $surface URL win on $view", async ({ surface, view }) => {
      const configStorageKey = storageKey.replace("sessionPanel", "rulesSessionPanel");
      for (const key of [storageKey, configStorageKey]) localStorage.setItem(key, "lead-1");
      const viewKey = view === "Config" ? configStorageKey : storageKey;
      const otherViewKey = view === "Config" ? storageKey : configStorageKey;
      serve({
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: true,
        override: serveRoster(
          rosterIdentity({ id: "designer", name: "Designer", active_session_id: "designer-1" }),
        ),
      });
      const panelSearch = surface === "ticket" ? `ticket=${TICKET_ID}` : "session=designer-1";
      const search = view === "Config" ? `tab=rules&${panelSearch}` : panelSearch;
      renderHome(true, `/projects/Payments?${search}`);

      if (surface === "ticket") {
        await screen.findByTestId("factory-ticket-panel");
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
      } else {
        expect(await screen.findByRole("complementary", { name: "Designer chat" })).toBeVisible();
      }
      expect(screen.getByTestId("location")).toHaveTextContent(search);
      await waitFor(() =>
        expect(localStorage.getItem(viewKey)).toBe(surface === "ticket" ? null : "designer-1"),
      );
      expect(localStorage.getItem(otherViewKey)).toBe(surface === "ticket" ? null : "lead-1");
      expect(localStorage.getItem(ticketStorageKey)).toBe(
        surface === "ticket" ? `ticket=${TICKET_ID}` : null,
      );
    });

    it.each([false, true])("reopens the ticket with its chat overlay (%s)", async (chat) => {
      sessionPanel.real = chat;
      serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
      const search = `ticket=${TICKET_ID}${chat ? "&chat=lead-1" : ""}`;
      renderHome(true, `/projects/Payments?${search}`);
      const panel = await screen.findByTestId("factory-ticket-panel");
      await within(panel).findByText("It loops after sign-in.");
      fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
      await screen.findByText("Elsewhere");
      fireEvent.click(screen.getByRole("link", { name: "Back to project" }));

      const restored = await screen.findByTestId("factory-ticket-panel");
      await within(restored).findByText("It loops after sign-in.");
      expect(screen.getByTestId("location")).toHaveTextContent(`?${search}`);
      if (chat) expect(screen.getByTestId("project-session-panel")).toBeVisible();
      else expect(restored).toBeVisible();
    });

    it.each(["Config", "Home"])("keeps the remembered ticket and chat through %s", async (view) => {
      sessionPanel.real = true;
      serve({
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: true,
        override: serveRoster(),
        extraSettings: () => ({ home_space_id: "unavailable-space" }),
      });
      const search = `ticket=${TICKET_ID}&chat=lead-1`;
      renderHome(true, `/projects/Payments?${search}`, {
        serverInfo: { features: { factory: true, spaces: true } },
      });
      const panel = await screen.findByTestId("factory-ticket-panel");
      await within(panel).findByText("It loops after sign-in.");
      const views = within(screen.getByRole("navigation", { name: "Project views" }));
      fireEvent.click(views.getByRole("link", { name: view }));
      await screen.findByTestId(view === "Config" ? "factory-rules-content" : "factory-home-space");
      expect(localStorage.getItem(ticketStorageKey)).toBe(search);
      fireEvent.click(views.getByRole("link", { name: "Board" }));
      expect(await screen.findByTestId("factory-ticket-panel")).toBeInTheDocument();
      await waitFor(() => expect(screen.getByTestId("project-session-panel")).toBeVisible());
      expect(screen.getByTestId("location")).toHaveTextContent(`?${search}`);
      fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
      await screen.findByText("Elsewhere");
      fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
      expect(await screen.findByTestId("project-session-panel")).toBeVisible();
      expect(screen.getByTestId("location")).toHaveTextContent(`?${search}`);
    });

    it.each([
      "close button",
      "Escape",
      "Config close button",
      "Config Escape",
      "Home close button",
      "Home Escape",
      "phone Back to board",
      "expanded Board",
      "direct Config close button",
      "direct Home close button",
    ])("forgets the ticket after its %s closes it", async (action) => {
      localStorage.setItem(storageKey, "lead-1");
      viewport.phone = action === "phone Back to board";
      if (viewport.phone) {
        mockProjectFolderMenu();
        viewport.real = true;
        vi.stubGlobal(
          "matchMedia",
          vi.fn((query: string) => ({
            matches: query === "(max-width: 1180.98px)",
            media: query,
            onchange: null,
            addListener: vi.fn(),
            removeListener: vi.fn(),
            addEventListener: vi.fn(),
            removeEventListener: vi.fn(),
            dispatchEvent: vi.fn(),
          })),
        );
      }
      const direct = action.startsWith("direct");
      const view = action.includes("Config") ? "Config" : action.includes("Home") ? "Home" : null;
      serve({
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: view !== null,
        override: serveRoster(),
        extraSettings: () => ({ home_space_id: "unavailable-space" }),
      });
      const tab = direct ? `tab=${view === "Config" ? "rules" : "home"}&` : "";
      renderHome(true, `/projects/Payments?${tab}ticket=${TICKET_ID}`, {
        serverInfo: { features: { factory: true, spaces: true } },
      });
      const panel = await screen.findByTestId("factory-ticket-panel");
      await within(panel).findByText("It loops after sign-in.");
      if (view !== null) {
        if (!direct) fireEvent.click(screen.getByRole("link", { name: view }));
        await screen.findByTestId(
          view === "Config" ? "factory-rules-content" : "factory-home-space",
        );
        expect(localStorage.getItem(ticketStorageKey)).toBe(`ticket=${TICKET_ID}`);
      }
      if (action === "expanded Board") {
        fireEvent.click(within(panel).getByRole("button", { name: "Expand ticket" }));
        fireEvent.click(within(panel).getByRole("link", { name: "Board" }));
      } else if (action === "phone Back to board") {
        fireEvent.click(within(panel).getByRole("link", { name: "Back to board" }));
      } else if (action.endsWith("Escape")) fireEvent.keyDown(panel, { key: "Escape" });
      else fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
      await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
      if (view !== null) {
        fireEvent.click(screen.getByRole("link", { name: "Board" }));
        await screen.findByTestId("factory-ticket-board");
        expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
        expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
      }
      expect(localStorage.getItem(ticketStorageKey)).toBeNull();
      expect(localStorage.getItem(storageKey)).toBeNull();
      expect(screen.queryByTestId("project-session-panel")).toBeNull();
      fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
      await screen.findByText("Elsewhere");
      fireEvent.click(screen.getByRole("link", { name: "Back to project" }));

      await screen.findByRole("button", {
        name: viewport.phone ? "Open Lead chat" : "Lead chat",
      });
      expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
      expect(screen.queryByTestId("project-session-panel")).toBeNull();
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
    });

    it.each(["ticket", "session"])(
      "restores a remembered %s on initial arrival",
      async (surface) => {
        localStorage.setItem(
          surface === "ticket" ? ticketStorageKey : storageKey,
          surface === "ticket" ? `ticket=${TICKET_ID}` : "lead-1",
        );
        serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
        renderHome(true);

        if (surface === "ticket") {
          const panel = await screen.findByTestId("factory-ticket-panel");
          expect(await within(panel).findByText("It loops after sign-in.")).toBeVisible();
        } else {
          expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
        }
        expect(screen.getByTestId("location")).toHaveTextContent(
          surface === "ticket" ? `?ticket=${TICKET_ID}` : "?session=lead-1",
        );
      },
    );

    it.each([
      { surface: "ticket", departure: "history", view: "Board" },
      { surface: "session", departure: "history", view: "Board" },
      { surface: "session", departure: "history", view: "Config" },
      { surface: "session", departure: "host page", view: "Board" },
      { surface: "session", departure: "Config", view: "Board" },
    ])(
      "keeps Back to a bare $view from restoring a remembered $surface (departure=$departure)",
      async ({ surface, departure, view }) => {
        const viewSearch = view === "Config" ? "?tab=rules" : "";
        const sessionKey =
          view === "Config" ? storageKey.replace("sessionPanel", "rulesSessionPanel") : storageKey;
        const key = surface === "ticket" ? ticketStorageKey : sessionKey;
        const choice = surface === "ticket" ? `ticket=${TICKET_ID}` : "lead-1";
        localStorage.setItem(key, choice);
        const host = departure !== "history";
        let rosterPending = host;
        let releaseRoster: (() => void) | undefined;
        const roster = serveRoster();
        serve({
          owned: true,
          level: LEVEL_EDIT,
          betaAvailable: true,
          override: (method, path) => {
            const reply = roster(method, path);
            if (!rosterPending || !reply) return reply;
            return new Promise<Reply>((resolve) => {
              releaseRoster = () => resolve(reply);
            });
          },
        });
        renderHome(
          true,
          undefined,
          host
            ? { routing: constantKeyRouting }
            : { entries: [`/projects/Payments${viewSearch}`, "/elsewhere"] },
        );
        if (host) {
          await waitFor(() => expect(releaseRoster).toBeTypeOf("function"));
          await screen.findByTestId("factory-ticket-board");
          expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
          fireEvent.click(
            screen.getByRole("link", {
              name: departure === "Config" ? "Config" : "Leave project",
            }),
          );
          if (departure === "Config") await screen.findByTestId("factory-rules-content");
          else await screen.findByText("Elsewhere");
        }
        fireEvent.click(
          within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
        );
        if (view === "Config") await screen.findByTestId("factory-rules-content");
        else await screen.findByRole("link", { name: /Fix the login redirect/ });
        if (host)
          await act(async () => {
            rosterPending = false;
            releaseRoster!();
          });
        await screen.findByRole("button", { name: "Lead chat" });
        // Flush the board arrival effects before checking that no panel was restored.
        await act(async () => {});
        expect(screen.getByTestId("location").textContent).toBe(`/projects/Payments${viewSearch}`);
        expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(localStorage.getItem(key)).toBe(choice);

        fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
        await screen.findByText("Elsewhere");
        fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
        if (surface === "ticket") await screen.findByTestId("factory-ticket-panel");
        else await screen.findByRole("complementary", { name: "Lead chat" });
        expect(screen.getByTestId("location")).toHaveTextContent(
          surface === "ticket"
            ? `?ticket=${TICKET_ID}`
            : `${viewSearch ? `${viewSearch}&` : "?"}session=lead-1`,
        );
      },
    );

    it.each(["ticket", "session", "tool"])(
      "lets an explicit %s URL override a remembered ticket",
      async (surface) => {
        localStorage.setItem(ticketStorageKey, `ticket=${TICKET_ID}`);
        serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
        const search =
          surface === "ticket"
            ? `ticket=${NEW_TICKET_ID}`
            : surface === "session"
              ? "session=lead-1"
              : "tool=files";
        renderHome(true, `/projects/Payments?${search}`);

        if (surface === "ticket") {
          const panel = await screen.findByTestId("factory-ticket-panel");
          await within(panel).findByText("It loops after sign-in.");
          expect(localStorage.getItem(ticketStorageKey)).toBe(`ticket=${NEW_TICKET_ID}`);
        } else if (surface === "session") {
          expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
          expect(localStorage.getItem(ticketStorageKey)).toBeNull();
        } else {
          expect(await screen.findByRole("tabpanel", { name: "Files" })).toBeVisible();
          expect(localStorage.getItem(ticketStorageKey)).toBe(`ticket=${TICKET_ID}`);
        }
        expect(screen.getByTestId("location")).toHaveTextContent(`?${search}`);
        if (surface !== "ticket") expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
      },
    );

    it("forgets a restored ticket when its existing read returns 403", async () => {
      let unavailable = false;
      const recorded = serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (_method, path) =>
          unavailable && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`
            ? [403, { error: { code: "not_found", message: "Unavailable" } }]
            : serveRoster()(_method, path),
      });
      renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`);
      const panel = await screen.findByTestId("factory-ticket-panel");
      await within(panel).findByText("It loops after sign-in.");
      fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
      await screen.findByText("Elsewhere");
      unavailable = true;
      fireEvent.click(screen.getByRole("link", { name: "Back to project" }));

      await waitFor(() => {
        expect(localStorage.getItem(ticketStorageKey)).toBeNull();
        expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
        expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
      });
      expect(
        recorded.filter(
          ({ method, path }) =>
            method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
        ),
      ).toHaveLength(2);
      fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
      await screen.findByText("Elsewhere");
      fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
      await screen.findByRole("button", { name: "Lead chat" });
      expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
    });

    it.each(["retired", "sessionless"])(
      "waits for the roster and clears a %s session",
      async (state) => {
        localStorage.setItem(storageKey, "old-session");
        let releaseRoster: (() => void) | undefined;
        const member = rosterIdentity({
          id: "designer",
          name: "Designer",
          active_session_id: state === "retired" ? "old-session" : null,
          retired: state === "retired" ? { retired_at: 1_700_000_200, reason: "Work moved" } : null,
        });
        const roster = serveRoster(member);
        serve({
          owned: true,
          level: LEVEL_EDIT,
          override: (method, path) => {
            const reply = roster(method, path);
            if (!reply) return undefined;
            return new Promise<Reply>((resolve) => {
              releaseRoster = () => resolve(reply);
            });
          },
        });
        renderHome(true);

        await waitFor(() => expect(releaseRoster).toBeTypeOf("function"));
        expect(localStorage.getItem(storageKey)).toBe("old-session");
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
        await act(async () => releaseRoster!());

        await waitFor(() => expect(localStorage.getItem(storageKey)).toBeNull());
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
      },
    );

    describe("remembered view", () => {
      const viewStorageKey = `omnigent.factoryBoard.view.viewer@example.test.${PROJECT_ID}`;
      const withViews = { serverInfo: { features: { factory: true, spaces: true } } };
      const serveViews = (override = serveRoster()) =>
        serve({
          owned: true,
          level: LEVEL_EDIT,
          betaAvailable: true,
          override,
          extraSettings: () => ({ home_space_id: "unavailable-space" }),
        });
      const location = () => screen.getByTestId("location").textContent;
      const currentView = () =>
        within(screen.getByRole("navigation", { name: "Project views" }))
          .getAllByRole("link")
          .find((link) => link.getAttribute("aria-current") === "page")?.textContent;

      it.each([
        { view: "Home", tab: "home", state: "none" },
        { view: "Home", tab: "home", state: "open" },
        { view: "Config", tab: "rules", state: "open" },
        { view: "Home", tab: "home", state: "closed" },
      ])("comes back to $view with the ticket $state there", async ({ view, tab, state }) => {
        serveViews();
        renderHome(
          true,
          state === "none" ? "/projects/Payments" : `/projects/Payments?ticket=${TICKET_ID}`,
          { ...withViews, reactStrictMode: true },
        );
        const content = view === "Config" ? "factory-rules-content" : "factory-home-space";
        const views = within(await screen.findByRole("navigation", { name: "Project views" }));
        fireEvent.click(views.getByRole("link", { name: view }));
        await screen.findByTestId(content);
        if (state !== "none") {
          const panel = await screen.findByTestId("factory-ticket-panel");
          await within(panel).findByText("It loops after sign-in.");
          if (state === "closed") {
            fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
            await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
          }
        }
        await waitFor(() => expect(localStorage.getItem(viewStorageKey)).toBe(tab));
        fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
        await screen.findByText("Elsewhere");
        // Each view drawn as current on the way back, switched to or inserted; never the Board.
        const shownViews = new Set<string | null>();
        const current = 'nav[aria-label="Project views"] a[aria-current="page"]';
        const noteShownViews = (records: MutationRecord[]) => {
          for (const { target, addedNodes, oldValue } of records) {
            if (oldValue === "page") shownViews.add(target.textContent);
            for (const node of [target, ...addedNodes])
              if (node instanceof Element)
                for (const link of [node, ...node.querySelectorAll(current)])
                  if (link.matches(current)) shownViews.add(link.textContent);
          }
        };
        const viewChanges = new MutationObserver(noteShownViews);
        viewChanges.observe(document.body, {
          subtree: true,
          childList: true,
          attributeFilter: ["aria-current"],
          attributeOldValue: true,
        });
        fireEvent.click(screen.getByRole("link", { name: "Back to project" }));

        expect(await screen.findByTestId(content)).toBeVisible();
        expect(currentView()).toBe(view);
        noteShownViews(viewChanges.takeRecords());
        viewChanges.disconnect();
        expect([...shownViews]).toEqual([view]);
        const ticketSearch = state === "open" ? `&ticket=${TICKET_ID}` : "";
        await waitFor(() =>
          expect(location()).toBe(`/projects/Payments?tab=${tab}${ticketSearch}`),
        );
        if (state === "open") {
          const panel = screen.getByTestId("factory-ticket-panel");
          expect(await within(panel).findByText("It loops after sign-in.")).toBeVisible();
        } else {
          expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
        }
        fireEvent.click(
          within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
        );
        expect(await screen.findByText("Elsewhere")).toBeVisible();
      });

      it.each([
        { link: "ticket", search: `ticket=${NEW_TICKET_ID}`, view: null, url: "" },
        { link: "tab", search: "tab=rules", view: "rules", url: "" },
        { link: "filter", search: "needs=you", view: null, url: `&ticket=${TICKET_ID}` },
      ])("lets an explicit $link link beat the remembered Home", async ({ search, view, url }) => {
        localStorage.setItem(viewStorageKey, "home");
        localStorage.setItem(ticketStorageKey, `ticket=${TICKET_ID}`);
        serveViews();
        renderHome(true, `/projects/Payments?${search}`, withViews);

        if (view === "rules") {
          await screen.findByTestId("factory-rules-content");
          expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
        } else {
          const panel = await screen.findByTestId("factory-ticket-panel");
          await within(panel).findByText("It loops after sign-in.");
        }
        await waitFor(() => expect(localStorage.getItem(viewStorageKey)).toBe(view));
        expect(currentView()).toBe(view === "rules" ? "Config" : "Board");
        expect(location()).toBe(`/projects/Payments?${search}${url}`);
      });

      it("comes back to the remembered view without a ticket it can't read", async () => {
        localStorage.setItem(viewStorageKey, "home");
        localStorage.setItem(ticketStorageKey, `ticket=${TICKET_ID}`);
        const roster = serveRoster();
        serveViews((method, path) =>
          path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`
            ? [403, { error: { code: "not_found", message: "Unavailable" } }]
            : roster(method, path),
        );
        renderHome(true, undefined, withViews);

        expect(await screen.findByTestId("factory-home-space")).toBeVisible();
        await waitFor(() => {
          expect(localStorage.getItem(ticketStorageKey)).toBeNull();
          expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
          expect(location()).toBe("/projects/Payments?tab=home");
        });
        expect(localStorage.getItem(viewStorageKey)).toBe("home");
      });

      it.each(["Board tab", "Back"])("stays on the Board after a %s to it", async (action) => {
        localStorage.setItem(viewStorageKey, "home");
        serveViews();
        renderHome(true, undefined, {
          ...withViews,
          ...(action === "Back" && { entries: ["/projects/Payments", "/elsewhere"] }),
        });
        if (action === "Back") {
          fireEvent.click(
            within(screen.getByTestId("history-controls")).getByRole("button", {
              name: "Back once",
            }),
          );
        } else {
          await screen.findByTestId("factory-home-space");
          expect(location()).toBe("/projects/Payments?tab=home");
          const views = within(screen.getByRole("navigation", { name: "Project views" }));
          fireEvent.click(views.getByRole("link", { name: "Board" }));
        }
        await screen.findByRole("link", { name: /Fix the login redirect/ });
        await waitFor(() => expect(localStorage.getItem(viewStorageKey)).toBeNull());
        expect(currentView()).toBe("Board");
        expect(location()).toMatch(/^\/projects\/Payments\??$/);

        fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
        await screen.findByText("Elsewhere");
        fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
        await screen.findByRole("link", { name: /Fix the login redirect/ });
        // Flush the board arrival effects before checking that no view was restored.
        await act(async () => {});
        expect(currentView()).toBe("Board");
        expect(location()).toBe("/projects/Payments");
      });

      it("brings Home back without the remembered session, which returns on the Board", async () => {
        localStorage.setItem(viewStorageKey, "home");
        localStorage.setItem(storageKey, "lead-1");
        serveViews();
        renderHome(true, undefined, withViews);

        expect(await screen.findByTestId("factory-home-space")).toBeVisible();
        await waitFor(() => expect(location()).toBe("/projects/Payments?tab=home"));
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(localStorage.getItem(storageKey)).toBe("lead-1");

        const views = within(screen.getByRole("navigation", { name: "Project views" }));
        fireEvent.click(views.getByRole("link", { name: "Board" }));
        expect(await screen.findByTestId("project-session-panel")).toBeVisible();
        await waitFor(() => expect(location()).toBe("/projects/Payments?session=lead-1"));
        expect(localStorage.getItem(viewStorageKey)).toBeNull();
      });

      it("keeps each view's Lead chat open or closed as the viewer switches views", async () => {
        const configStorageKey = storageKey.replace("sessionPanel", "rulesSessionPanel");
        serveViews();
        renderHome(true, undefined, withViews);
        const views = within(await screen.findByRole("navigation", { name: "Project views" }));
        const showView = async (view: string, content: string | null) => {
          fireEvent.click(views.getByRole("link", { name: view }));
          if (content) expect(await screen.findByTestId(content)).toBeVisible();
          else await screen.findByRole("link", { name: /Fix the login redirect/ });
          expect(currentView()).toBe(view);
        };
        fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
        await screen.findByRole("complementary", { name: "Lead chat" });
        // Clicking the view already shown keeps its chat.
        await showView("Board", null);
        expect(screen.getByRole("complementary", { name: "Lead chat" })).toBeVisible();
        expect(location()).toBe("/projects/Payments?session=lead-1");
        expect(localStorage.getItem(storageKey)).toBe("lead-1");

        await showView("Config", "factory-rules-content");
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(location()).toBe("/projects/Payments?tab=rules");
        fireEvent.click(screen.getByRole("button", { name: "Lead chat" }));
        expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
        expect(screen.getByTestId("factory-rules-content")).toBeVisible();
        expect(location()).toBe("/projects/Payments?tab=rules&session=lead-1");
        await waitFor(() => expect(localStorage.getItem(configStorageKey)).toBe("lead-1"));
        await showView("Config", "factory-rules-content");
        expect(screen.getByRole("complementary", { name: "Lead chat" })).toBeVisible();
        expect(location()).toBe("/projects/Payments?tab=rules&session=lead-1");
        expect(localStorage.getItem(configStorageKey)).toBe("lead-1");

        await showView("Home", "factory-home-space");
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        await showView("Board", null);
        expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
        await waitFor(() => expect(location()).toBe("/projects/Payments?session=lead-1"));
        await showView("Config", "factory-rules-content");
        expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
        await waitFor(() => expect(location()).toBe("/projects/Payments?tab=rules&session=lead-1"));

        // Closing Config's chat leaves the Board's open.
        fireEvent.click(screen.getByRole("button", { name: "Lead chat" }));
        await waitFor(() => expect(screen.queryByTestId("project-session-panel")).toBeNull());
        expect(localStorage.getItem(configStorageKey)).toBeNull();
        expect(localStorage.getItem(storageKey)).toBe("lead-1");
        await showView("Board", null);
        expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
        await showView("Config", "factory-rules-content");
        // Config's restore has run once it records Config as the last view.
        await waitFor(() => expect(localStorage.getItem(viewStorageKey)).toBe("rules"));
        expect(localStorage.getItem(configStorageKey)).toBeNull();
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(location()).toBe("/projects/Payments?tab=rules");

        // Searching from Config shows the Board without carrying Config's chat there.
        await showView("Board", null);
        fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
        await waitFor(() => expect(screen.queryByTestId("project-session-panel")).toBeNull());
        expect(localStorage.getItem(storageKey)).toBeNull();
        await showView("Config", "factory-rules-content");
        fireEvent.click(screen.getByRole("button", { name: "Lead chat" }));
        await waitFor(() => expect(localStorage.getItem(configStorageKey)).toBe("lead-1"));
        fireEvent.change(screen.getByRole("searchbox", { name: "Search tickets" }), {
          target: { value: "login redirect" },
        });
        await screen.findByRole("region", { name: "Ticket search results" });
        expect(currentView()).toBe("Board");
        await waitFor(() => expect(localStorage.getItem(viewStorageKey)).toBeNull());
        expect(location()).toBe("/projects/Payments");
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(localStorage.getItem(storageKey)).toBeNull();
        expect(localStorage.getItem(configStorageKey)).toBe("lead-1");
      });

      it("comes back to Home with the Lead chat left open beside it", async () => {
        const homeStorageKey = storageKey.replace("sessionPanel", "homeSessionPanel");
        serveViews();
        renderHome(true, "/projects/Payments?tab=home", withViews);
        expect(await screen.findByTestId("factory-home-space")).toBeVisible();
        fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
        expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
        expect(screen.getByTestId("factory-home-space")).toBeVisible();
        await waitFor(() => expect(localStorage.getItem(homeStorageKey)).toBe("lead-1"));
        expect(localStorage.getItem(storageKey)).toBeNull();

        fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
        await screen.findByText("Elsewhere");
        fireEvent.click(screen.getByRole("link", { name: "Back to project" }));

        expect(await screen.findByTestId("factory-home-space")).toBeVisible();
        expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
        await waitFor(() => expect(location()).toBe("/projects/Payments?tab=home&session=lead-1"));
        expect(currentView()).toBe("Home");
      });

      it("lets a ticket opened beside Home replace every view's remembered chat", async () => {
        const homeStorageKey = storageKey.replace("sessionPanel", "homeSessionPanel");
        const configStorageKey = storageKey.replace("sessionPanel", "rulesSessionPanel");
        for (const key of [storageKey, homeStorageKey, configStorageKey])
          localStorage.setItem(key, "lead-1");
        serveViews();
        renderHome(true, `/projects/Payments?tab=home&ticket=${TICKET_ID}`, withViews);
        const panel = await screen.findByTestId("factory-ticket-panel");
        await within(panel).findByText("It loops after sign-in.");
        await waitFor(() => {
          expect(localStorage.getItem(storageKey)).toBeNull();
          expect(localStorage.getItem(homeStorageKey)).toBeNull();
          expect(localStorage.getItem(configStorageKey)).toBeNull();
        });
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
      });

      it.each(
        ["page load", "in-app link"].flatMap((arrival) => [
          { arrival, view: "home", unavailable: "no linked Home space", betaAvailable: true },
          { arrival, view: "rules", unavailable: "no Config beta", betaAvailable: false },
        ]),
      )("reopens the session on $arrival when $view has $unavailable", async (scenario) => {
        localStorage.setItem(viewStorageKey, scenario.view);
        localStorage.setItem(storageKey, "lead-1");
        serve({
          owned: true,
          level: LEVEL_EDIT,
          betaAvailable: scenario.betaAvailable,
          override: serveRoster(),
        });
        const fromLink = scenario.arrival === "in-app link";
        renderHome(true, undefined, { ...withViews, ...(fromLink && { entries: ["/elsewhere"] }) });
        if (fromLink) fireEvent.click(await screen.findByRole("link", { name: "Back to project" }));

        expect(await screen.findByTestId("project-session-panel")).toBeVisible();
        await waitFor(() => expect(location()).toBe("/projects/Payments?session=lead-1"));
        const content = scenario.view === "home" ? "factory-home-space" : "factory-rules-content";
        expect(screen.queryByTestId(content)).toBeNull();
        expect(localStorage.getItem(viewStorageKey)).toBeNull();
      });

      it("restores the remembered Home once a viewer unknown on arrival is known", async () => {
        identity.owner = null;
        localStorage.setItem(viewStorageKey, "home");
        localStorage.setItem(ticketStorageKey, `ticket=${TICKET_ID}`);
        serveViews();
        renderHome(true, undefined, withViews);
        await screen.findByRole("link", { name: /Fix the login redirect/ });

        act(() => {
          identity.owner = "viewer@example.test";
          for (const listener of identity.listeners) listener();
        });

        expect(await screen.findByTestId("factory-home-space")).toBeVisible();
        await waitFor(() =>
          expect(location()).toBe(`/projects/Payments?tab=home&ticket=${TICKET_ID}`),
        );
        expect(localStorage.getItem(viewStorageKey)).toBe("home");
      });

      it("comes back to the remembered Home through a project without Factory", async () => {
        localStorage.setItem(viewStorageKey, "home");
        const roster = serveRoster();
        const ledger = { id: "ledger-project", name: "Ledger", factory_enabled: false };
        serveViews((method, path) =>
          path === "/v1/sessions/projects"
            ? [200, [{ id: PROJECT_ID, name: "Payments" }, ledger]]
            : roster(method, path),
        );
        renderHome(true, undefined, withViews);
        expect(await screen.findByTestId("factory-home-space")).toBeVisible();

        fireEvent.click(screen.getByRole("link", { name: "Open Ledger" }));
        await waitFor(() => expect(screen.queryByTestId("factory-ticket-board")).toBeNull());
        fireEvent.click(screen.getByRole("link", { name: "Back to project" }));

        expect(await screen.findByTestId("factory-home-space")).toBeVisible();
        await waitFor(() => expect(location()).toBe("/projects/Payments?tab=home"));
        expect(localStorage.getItem(viewStorageKey)).toBe("home");
      });
    });

    it("isolates a different viewer's and project's remembered session", async () => {
      localStorage.setItem(storageKey.replace("viewer@", "other@"), "lead-1");
      localStorage.setItem(storageKey.replace(PROJECT_ID, "other-project"), "lead-1");
      localStorage.setItem(ticketStorageKey.replace("viewer@", "other@"), `ticket=${TICKET_ID}`);
      localStorage.setItem(
        ticketStorageKey.replace(PROJECT_ID, "other-project"),
        `ticket=${TICKET_ID}`,
      );
      serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
      renderHome(true);

      await screen.findByRole("button", { name: "Lead chat" });
      expect(screen.queryByTestId("project-session-panel")).toBeNull();
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
    });

    it("leaves the preference alone with Factory off", async () => {
      localStorage.setItem(storageKey, "lead-1");
      localStorage.setItem(ticketStorageKey, `ticket=${TICKET_ID}`);
      serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
      const getItem = vi.spyOn(Storage.prototype, "getItem");
      renderHome(false);

      await screen.findByTestId("sessions-board");
      expect(screen.queryByTestId("project-session-panel")).toBeNull();
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
      expect(getItem).not.toHaveBeenCalledWith(storageKey);
      expect(getItem).not.toHaveBeenCalledWith(ticketStorageKey);
      getItem.mockRestore();
      expect(localStorage.getItem(storageKey)).toBe("lead-1");
      expect(localStorage.getItem(ticketStorageKey)).toBe(`ticket=${TICKET_ID}`);
    });
  });

  it("opens the Lead's chat when the page asks for it", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, "/projects/Payments?lead=open");

    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/projects\/Payments\?session=lead-1$/,
    );
  });

  it("reads the roster afresh, so a replaced Lead session doesn't open", async () => {
    let releaseRoster: (() => void) | undefined;
    const current = serveLeadSession("lead-1");
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        const reply = current(method, path);
        if (!reply) return undefined;
        return new Promise<Reply>((resolve) => {
          releaseRoster = () => resolve(reply);
        });
      },
    });
    // A roster read moments ago is still fresh, so only the request's own read replaces it.
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, staleTime: 60_000 } },
    });
    const stale = serveLeadSession("lead-old")("GET", `/v1/projects/${PROJECT_ID}/identities`)!;
    client.setQueryData(factoryKeys.identities(PROJECT_ID), stale[1]);
    renderHome(true, "/projects/Payments?lead=open", { client });

    await waitFor(() => expect(releaseRoster).toBeTypeOf("function"));
    expect(screen.getByTestId("location")).toHaveTextContent("?lead=open");
    await act(async () => releaseRoster!());
    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/projects\/Payments\?session=lead-1$/,
    );
  });

  it("drops the request and says so when the roster can't be read", async () => {
    const error = vi.spyOn(toast, "error");
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) =>
        path === `/v1/projects/${PROJECT_ID}/identities`
          ? [500, { error: { code: "internal", message: "Unavailable" } }]
          : undefined,
    });
    renderHome(true, "/projects/Payments?lead=open");

    await waitFor(() =>
      expect(error).toHaveBeenCalledWith("Couldn’t open Lead chat. Try again.", expect.anything()),
    );
    // The request is dropped from the address a render after the toast.
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/),
    );
    expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull();
  });

  it("waits for a Lead whose session is starting, then opens its chat", async () => {
    let finishStart: (() => void) | undefined;
    let leadSession: string | null = null;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        if (
          method === "POST" &&
          path === `/v1/projects/${PROJECT_ID}/identities/orchestrator/session`
        )
          return new Promise<Reply>((resolve) => {
            finishStart = () => {
              leadSession = "lead-1";
              resolve([200, { session_id: "lead-1", started: true }]);
            };
          });
        return serveLeadSession(leadSession)(method, path);
      },
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const start = renderHook(() => useStartFactoryLead(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    act(() => start.result.current.mutate(PROJECT_ID));
    renderHome(true, "/projects/Payments?lead=open", { client });

    await screen.findByTestId("factory-ticket-board");
    await waitFor(() => expect(finishStart).toBeTypeOf("function"));
    expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull();
    expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent("?lead=open");

    await act(async () => finishStart!());
    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/projects\/Payments\?session=lead-1$/,
    );
  });

  it("opens the Team tool for a Lead with no session, where it starts", async () => {
    const info = vi.spyOn(toast, "info");
    serve({ owned: true, level: LEVEL_EDIT, override: serveLeadSession(null) });
    renderHome(true, "/projects/Payments?lead=open");

    const team = await screen.findByRole("tabpanel", { name: "Team" });
    expect(within(team).getByText("No session")).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments\?tool=team$/);
    expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull();
    expect(info).toHaveBeenCalledWith("Lead has no session", expect.anything());
  });

  it.each([
    [503, "runner_unavailable", "The role session is still starting, retry the request", 2],
    [503, "runner_unavailable", "No session plane is available", 1],
    [400, "factory_role_agent_required", "Connect a host to start the Lead", 1],
  ] as const)(
    "handles a Lead start response of %s %s (%s)",
    async (status, code, message, attempts) => {
      const error = vi.spyOn(toast, "error");
      const info = vi.spyOn(toast, "info");
      const startPath = `/v1/projects/${PROJECT_ID}/identities/orchestrator/session`;
      let roster = serveLeadSession(null);
      const requests = serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (method, path) =>
          method === "POST" && path === startPath
            ? [status, { error: { code, message } }]
            : roster(method, path),
      });
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const start = renderHook(() => useStartFactoryLead(), {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      });
      const session = await act(() =>
        start.result.current.mutateAsync(PROJECT_ID).catch(() => undefined),
      );
      const path = projectLeadLandingPath("Payments", PROJECT_ID, session, true)!;
      renderHome(true, path, { client });
      expect(requests.filter((request) => request.path === startPath)).toHaveLength(attempts);
      if (attempts === 2) {
        await waitFor(() =>
          expect(info).toHaveBeenCalledWith("The Lead is still starting", expect.anything()),
        );
        expect(screen.getByTestId("location")).toHaveTextContent("lead=open");
        expect(error).not.toHaveBeenCalled();
        roster = serveLeadSession("lead-1");
        const ready = roster("GET", `/v1/projects/${PROJECT_ID}/identities`)!;
        client.setQueryData(factoryKeys.identities(PROJECT_ID), ready[1]);
        expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
      } else {
        expect(await screen.findByRole("tabpanel", { name: "Team" })).toBeVisible();
        expect(error).toHaveBeenCalledWith(message, expect.anything());
      }
    },
  );

  it("keeps a panel the viewer opens while the Lead's session starts", async () => {
    let finishStart: (() => void) | undefined;
    let leadSession: string | null = null;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        if (
          method === "POST" &&
          path === `/v1/projects/${PROJECT_ID}/identities/orchestrator/session`
        )
          return new Promise<Reply>((resolve) => {
            finishStart = () => {
              leadSession = "lead-1";
              resolve([200, { session_id: "lead-1", started: true }]);
            };
          });
        return serveLeadSession(leadSession)(method, path);
      },
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const start = renderHook(() => useStartFactoryLead(), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    act(() => start.result.current.mutate(PROJECT_ID));
    renderHome(true, "/projects/Payments?lead=open", { client });
    await screen.findByTestId("factory-ticket-board");
    await waitFor(() => expect(finishStart).toBeTypeOf("function"));

    fireEvent.click(await screen.findByRole("button", { name: /New ticket/ }));
    expect(screen.getByRole("region", { name: "New ticket" })).toBeVisible();
    await act(async () => finishStart!());
    await waitFor(() => expect(screen.getByTestId("location")).not.toHaveTextContent("lead=open"));
    expect(screen.getByRole("region", { name: "New ticket" })).toBeVisible();
    expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent("ticket=new");
  });

  it("opens under the app's StrictMode effect replay", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, undefined, { reactStrictMode: true });

    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));

    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
  });

  it("opens the same Lead session beside the board, expands it, and closes by toggle or Escape", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true);
    const board = await screen.findByTestId("factory-ticket-board");
    const lead = await screen.findByRole("button", { name: "Lead chat" });
    expect(lead).toHaveAttribute("aria-pressed", "false");
    // Wider screens open the Lead only from the tool rail, not from the header too.
    expect(screen.queryByTestId("project-lead-button")).not.toBeInTheDocument();

    fireEvent.click(lead);
    const panel = await screen.findByRole("complementary", { name: "Lead chat" });
    expect(panel).toBeVisible();
    expect(board).toBeVisible();
    expect(screen.getByTestId("project-session-panel")).toHaveTextContent("Lead");
    expect(screen.getByTestId("location")).toHaveTextContent("?session=lead-1");
    expect(lead).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(within(panel).getByRole("link", { name: "Open full session" }));
    expect(screen.getByText("Full session page")).toBeInTheDocument();
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
    );
    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("?session=lead-1");

    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
    await waitFor(() =>
      expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull(),
    );
    expect(screen.getByTestId("location")).not.toHaveTextContent("session=");

    fireEvent.click(screen.getByRole("button", { name: "Lead chat" }));
    let composer = await screen.findByRole("textbox", { name: "Message" });
    composer.focus();
    expect(composer).toHaveFocus();
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull(),
    );
    await waitFor(() => expect(screen.getByRole("button", { name: "Lead chat" })).toHaveFocus());

    fireEvent.click(screen.getByRole("button", { name: "Lead chat" }));
    const reopened = await screen.findByRole("complementary", { name: "Lead chat" });
    // Let React run the board's effect that attaches the Escape listener after the panel mounts.
    await act(async () => {});
    composer = within(reopened).getByRole("textbox", { name: "Message" });
    composer.focus();
    expect(composer).toHaveFocus();
    fireEvent.keyDown(composer, { key: "Escape" });
    await waitFor(() =>
      expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull(),
    );
    await waitFor(() => expect(screen.getByRole("button", { name: "Lead chat" })).toHaveFocus());
  });

  it.each(["Config", "Home"])("reopens the Lead panel after returning from %s", async (view) => {
    identity.owner = "viewer@example.test";
    serve({
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: serveRoster(),
      extraSettings: () => ({ home_space_id: "unavailable-space" }),
    });
    renderHome(true, undefined, { serverInfo: { features: { factory: true, spaces: true } } });
    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
    await screen.findByRole("complementary", { name: "Lead chat" });

    const views = within(screen.getByRole("navigation", { name: "Project views" }));
    fireEvent.click(views.getByRole("link", { name: view }));

    await screen.findByTestId(view === "Config" ? "factory-rules-content" : "factory-home-space");
    expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent(
      view === "Config" ? "?tab=rules" : "?tab=home",
    );
    expect(screen.getByTestId("location")).not.toHaveTextContent("session=");

    fireEvent.click(views.getByRole("link", { name: "Board" }));
    expect(await screen.findByTestId("factory-ticket-board")).toBeVisible();
    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("?session=lead-1");
    expect(screen.getByRole("button", { name: "Lead chat" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("refreshes a cached Lead before opening its current session", async () => {
    let reads = 0;
    const roster = serveRoster();
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        const reply = roster(method, path);
        if (!reply) return undefined;
        reads += 1;
        const [status, page] = reply;
        return [
          status,
          {
            ...(page as Record<string, unknown>),
            data: [
              {
                ...((page as { data: Record<string, unknown>[] }).data[0] ?? {}),
                active_session_id: reads === 1 ? "lead-old" : "lead-current",
              },
            ],
          },
        ];
      },
    });
    renderHome(true);
    const lead = await screen.findByRole("button", { name: "Lead chat" });
    lead.focus();

    fireEvent.click(lead);

    await screen.findByRole("complementary", { name: "Lead chat" });
    expect(screen.getByTestId("location")).toHaveTextContent("?session=lead-current");
    expect(lead).toHaveFocus();
  });

  it("explains when the current Lead session cannot be refreshed", async () => {
    let reads = 0;
    const roster = serveRoster();
    const error = vi.spyOn(toast, "error");
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        const reply = roster(method, path);
        if (!reply) return undefined;
        reads += 1;
        return reads === 1 ? reply : [503, { detail: "Temporarily unavailable" }];
      },
    });
    renderHome(true);

    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));

    await waitFor(() =>
      expect(error).toHaveBeenCalledExactlyOnceWith("Couldn’t open Lead chat. Try again."),
    );
    expect(screen.getByRole("button", { name: "Lead chat" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.getByTestId("location")).not.toHaveTextContent("session=");
  });

  it("explains when the Lead no longer has an active session", async () => {
    let reads = 0;
    const roster = serveRoster();
    const info = vi.spyOn(toast, "info");
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        const reply = roster(method, path);
        if (!reply) return undefined;
        reads += 1;
        if (reads === 1) return reply;
        const [status, page] = reply;
        return [
          status,
          {
            ...(page as Record<string, unknown>),
            data: [
              {
                ...((page as { data: Record<string, unknown>[] }).data[0] ?? {}),
                active_session_id: null,
              },
            ],
          },
        ];
      },
    });
    renderHome(true);

    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));

    await waitFor(() => expect(info).toHaveBeenCalledExactlyOnceWith("Lead has no session"));
    expect(screen.queryByRole("button", { name: "Lead chat" })).not.toBeInTheDocument();
    expect(screen.getByTestId("location")).not.toHaveTextContent("session=");
  });

  it("restores an active non-Lead team member from the panel URL", async () => {
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: serveRoster(
        rosterIdentity({ id: "designer", name: "Designer", active_session_id: "designer-1" }),
      ),
    });

    renderHome(true, "/projects/Payments?session=designer-1");

    expect(await screen.findByRole("complementary", { name: "Designer chat" })).toBeVisible();
    expect(screen.getByTestId("project-session-panel")).toHaveTextContent("Designer");
    expect(screen.getByTestId("factory-ticket-board")).toBeVisible();
  });

  it.each([
    ["", false],
    [", keeping it while the board restores a saved filter", true],
  ])(
    "offers Back to the chat the panel moved from, as the browser's Back does%s",
    async (_case, savedFilter) => {
      identity.owner = "owner@example.com";
      if (savedFilter)
        writeSavedTicketFilters(ticketFilterStorageKey(PROJECT_ID, "owner@example.com"), {
          needs: "input",
          owners: [],
        });
      serve({
        owned: true,
        level: LEVEL_EDIT,
        extraSettings: () =>
          savedFilter
            ? {
                ticket_filters: true,
                ticket_action_filters: { needs: ["you", "input"], unknown_counts: true },
              }
            : {},
        override: serveRoster(
          rosterIdentity({ id: "designer", name: "Designer", active_session_id: "designer-1" }),
        ),
      });
      renderHome(true, "/projects/Payments?session=designer-1");
      const history = within(screen.getByTestId("history-controls"));
      let panel = await screen.findByRole("complementary", { name: "Designer chat" });
      // The panel opened on this chat, so there's no earlier one to go back to.
      expect(within(panel).queryByRole("button", { name: /^Back/ })).toBeNull();

      fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
      panel = await screen.findByRole("complementary", { name: "Lead chat" });
      // The push arrives without filters, so the board replaces its entry to add the saved one.
      if (savedFilter)
        await waitFor(() =>
          expect(screen.getByTestId("location")).toHaveTextContent("needs=input"),
        );
      fireEvent.click(await within(panel).findByRole("button", { name: "Back to Designer" }));
      panel = await screen.findByRole("complementary", { name: "Designer chat" });
      expect(screen.getByTestId("location")).toHaveTextContent("?session=designer-1");
      expect(panel).toHaveFocus();
      expect(within(panel).queryByRole("button", { name: /^Back/ })).toBeNull();

      // Forward keeps the way back, and the browser's Back takes it too.
      fireEvent.click(history.getByRole("button", { name: "Forward once" }));
      panel = await screen.findByRole("complementary", { name: "Lead chat" });
      expect(within(panel).getByRole("button", { name: "Back to Designer" })).toBeVisible();
      fireEvent.click(history.getByRole("button", { name: "Back once" }));
      expect(await screen.findByRole("complementary", { name: "Designer chat" })).toBeVisible();
    },
  );

  it("doesn't offer Back to the chat the panel already shows", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, undefined, {
      entries: [
        {
          pathname: "/projects/Payments",
          search: "?session=lead-1",
          state: withPreviousPanelSession(null, "lead-1"),
        },
      ],
    });
    const panel = await screen.findByRole("complementary", { name: "Lead chat" });
    expect(within(panel).queryByRole("button", { name: /^Back/ })).toBeNull();
  });

  it("offers Config's Back only while the chat's role is live on that session", async () => {
    serve({ owned: true, level: LEVEL_EDIT, betaAvailable: true, override: serveRoster() });
    renderHome(true, undefined, {
      factoryAvailable: true,
      entries: [
        "/projects/Payments?session=lead-0",
        {
          pathname: "/projects/Payments",
          search: "?tab=rules&rules_section=team",
          state: teamEditorReturnState("lead-0"),
        },
      ],
    });
    const team = within(await screen.findByRole("navigation", { name: "Team" }));
    await team.findByRole("button", { name: "Lead" });
    // The Lead has moved on to a new session, so there's no chat left to name.
    expect(screen.queryByRole("button", { name: /^Back to/ })).toBeNull();
  });

  it("leaves focus alone when Config's Back lands without a chat panel", async () => {
    serve({ owned: true, level: LEVEL_EDIT, betaAvailable: true, override: serveRoster() });
    renderHome(true, undefined, {
      factoryAvailable: true,
      entries: [
        // The card was read away from the side panel, so Back lands on the board alone.
        "/projects/Payments",
        {
          pathname: "/projects/Payments",
          search: "?tab=rules&rules_section=team",
          state: teamEditorReturnState("lead-1"),
        },
      ],
    });
    fireEvent.click(await screen.findByRole("button", { name: "Back to Lead" }));
    await waitFor(() => expect(screen.getByTestId("location")).not.toHaveTextContent("tab="));
    expect(screen.queryByRole("complementary", { name: /chat$/ })).toBeNull();
    // A panel opened later the usual way doesn't take focus for that Back.
    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
    expect(await screen.findByRole("complementary", { name: "Lead chat" })).not.toHaveFocus();
  });

  it("returns from the team editor to the chat whose team card opened it", async () => {
    serve({
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: serveRoster(
        rosterIdentity({ id: "designer", name: "Designer", active_session_id: "designer-1" }),
      ),
    });
    renderHome(true, undefined, {
      factoryAvailable: true,
      entries: [
        "/projects/Payments",
        "/projects/Payments?session=lead-1",
        {
          pathname: "/projects/Payments",
          search: "?tab=rules&rules_section=team&team_member=designer",
          state: teamEditorReturnState("lead-1"),
        },
      ],
    });
    await screen.findByTestId("factory-team-editor");
    // Another role picked in the editor keeps the way back to the chat.
    fireEvent.click(
      within(await screen.findByRole("navigation", { name: "Team" })).getByRole("button", {
        name: "Lead",
      }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("location")).not.toHaveTextContent("team_member="),
    );
    // So does another Config section, and a click on the open one adds no entry.
    const sections = within(screen.getByRole("navigation", { name: "Config sections" }));
    fireEvent.click(sections.getByRole("link", { name: "Mandate" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).not.toHaveTextContent("rules_section="),
    );
    fireEvent.click(sections.getByRole("link", { name: "Mandate" }));
    const back = await screen.findByRole("button", { name: "Back to Lead" });
    // The label stays short; the accessible name and tooltip name the chat.
    expect(back).toHaveTextContent(/^Back$/);
    fireEvent.click(back);
    const panel = await screen.findByRole("complementary", { name: "Lead chat" });
    expect(screen.getByTestId("location")).toHaveTextContent(/\?session=lead-1$/);
    await waitFor(() => expect(panel).toHaveFocus());
  });

  it.each([
    [
      "retired member",
      "archivist-1",
      rosterIdentity({
        id: "archivist",
        name: "Archivist",
        active_session_id: "archivist-1",
        retired: { retired_at: 1_700_000_200, reason: "Work moved" },
      }),
    ],
    [
      "unknown session",
      "missing-1",
      rosterIdentity({ id: "designer", name: "Designer", active_session_id: "designer-1" }),
    ],
  ])("does not restore a %s from the panel URL", async (_case, sessionId, member) => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster(member) });

    renderHome(true, `/projects/Payments?session=${sessionId}`);

    await screen.findByTestId("factory-ticket-board");
    await screen.findByRole("button", { name: "Lead chat" });
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  it("returns phone session closes to the project actions trigger", async () => {
    viewport.phone = true;
    mockProjectFolderMenu();
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: serveRoster(
        rosterIdentity({ id: "designer", name: "Designer", active_session_id: "designer-1" }),
      ),
    });
    try {
      renderHome(true);
      const projectActions = await screen.findByRole("button", {
        name: "Project actions for Payments",
      });

      async function openDesigner() {
        openProjectMenu();
        fireEvent.click(await screen.findByRole("menuitem", { name: "Team" }));
        const team = await screen.findByRole("tabpanel", { name: "Team" });
        fireEvent.click(within(team).getByRole("link", { name: "Designer" }));
        return screen.findByRole("complementary", { name: "Designer chat" });
      }

      let panel = await openDesigner();
      fireEvent.click(within(panel).getByRole("button", { name: "Close panel" }));
      await waitFor(() => expect(projectActions).toHaveFocus());

      panel = await openDesigner();
      fireEvent.keyDown(within(panel).getByRole("textbox", { name: "Message" }), {
        key: "Escape",
      });
      await waitFor(() => expect(projectActions).toHaveFocus());
    } finally {
      viewport.phone = false;
    }
  });

  it("restores the Lead panel from the URL and fills a phone while hiding the board", async () => {
    viewport.phone = true;
    mockProjectFolderMenu();
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, "/projects/Payments?session=lead-1");

    const panel = await screen.findByRole("complementary", { name: "Lead chat" });
    expect(panel).toHaveClass("w-full", "flex-1");
    expect(panel).toHaveFocus();
    expect(screen.getByTestId("factory-ticket-board")).not.toBeVisible();
    expect(screen.getByRole("button", { name: "Close Lead chat" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );

    fireEvent.click(within(panel).getByRole("link", { name: "Open full session" }));
    expect(await screen.findByText("Full session page")).toBeVisible();
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
    );

    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toHaveFocus();
  });

  it("removes the Lead action when the identities API reports no Lead", async () => {
    const recorded = serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true);
    await screen.findByTestId("factory-ticket-board");
    await waitFor(() =>
      expect(
        recorded.some(({ path }) => path.endsWith("/identities?limit=100&include_sessions=true")),
      ).toBe(true),
    );
    expect(screen.queryByTestId("project-lead-button")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Lead chat/ })).not.toBeInTheDocument();
  });
});

describe("Factory ticket filters across navigation", () => {
  const LEDGER_ID = "1".repeat(32);
  const VIEWER = "owner@example.com";
  const SAM = "sam@example.test";
  const ask = { reason: "question", question: "Which layout?", responders: [VIEWER] };
  const row = (title: string, ownerId: string, openAsk: object | null, id: string) => ({
    ...ticket({ id, title, ask: openAsk }),
    owner_id: ownerId,
  });
  const PAYMENTS_ROWS = [
    row("Payments mine waiting", VIEWER, ask, "b".repeat(32)),
    row("Payments mine quiet", VIEWER, null, "c".repeat(32)),
    row("Payments Sam waiting", SAM, ask, "d".repeat(32)),
    row("Payments Sam quiet", SAM, null, "e".repeat(32)),
  ];
  const LEDGER_ROWS = [row("Ledger mine waiting", VIEWER, ask, "f".repeat(32))];
  const list = (data: unknown[]) => ({ object: "list", data, next_cursor: null });

  /** Shows the owners and ticket actions the board filters by, as the server reports them. */
  function shownRows(rows: { owner_id: string; ask: object | null }[], url: URL) {
    const owners = url.searchParams.getAll("owner");
    const needs = url.searchParams.get("needs");
    return rows.filter(
      (candidate) =>
        (owners.length === 0 || owners.includes(candidate.owner_id)) &&
        (needs !== "you" || candidate.ask !== null),
    );
  }

  /** Serves Payments (with its Lead) and Ledger, each with its own tickets and settings. */
  function serveProjects(options: { handoffs?: boolean; level?: number } = {}) {
    identity.owner = VIEWER;
    const level = options.level ?? LEVEL_EDIT;
    const state = {
      handoffs: options.handoffs ?? false,
      level,
      settingsReady: null as Promise<void> | null,
    };
    const projects = [
      { id: PROJECT_ID, name: "Payments", rows: PAYMENTS_ROWS },
      { id: LEDGER_ID, name: "Ledger", rows: LEDGER_ROWS },
    ];
    const roster = serveRoster();
    const recorded = serve({
      owned: true,
      level,
      override: (method, path, _body, url) => {
        if (path === "/v1/sessions/projects")
          return [200, projects.map(({ id, name }) => ({ id, name }))];
        const match = /^\/v1\/projects\/([0-9a-f]+)(\/.*)?$/.exec(path);
        const project = projects.find((candidate) => candidate.id === match?.[1]);
        if (!project || !match) return undefined;
        const rest = match[2] ?? "";
        if (rest === "")
          return [
            200,
            { id: project.id, name: project.name, config: { factory: { enabled: true } } },
          ];
        if (rest === "/factory") {
          const reply: Reply = [
            200,
            {
              project_id: project.id,
              enabled: true,
              mandate: "",
              stages: {
                stages: [
                  { id: "open", name: "Open", is_complete: false },
                  { id: "done", name: "Done", is_complete: true },
                ],
                initial_stage_id: "open",
              },
              permission_level: state.level,
              max_concurrent_helpers: 10,
              ticket_filters: true,
              ticket_owner_handoffs: state.handoffs,
              ticket_filter_groups: ["owner"],
              ticket_action_filters: { needs: ["you", "input"], unknown_counts: true },
            },
          ];
          return state.settingsReady ? state.settingsReady.then(() => reply) : reply;
        }
        if (rest === "/identities")
          return roster(method, path) ?? [200, { ...list([]), router_identity_id: null }];
        if (rest === "/files" || rest === "/files/folders" || rest === "/read-state")
          return [200, list([])];
        if (rest === "/tickets/summary")
          return [
            200,
            {
              stages: [
                {
                  id: "open",
                  name: "Open",
                  count: shownRows(project.rows, url).length,
                  more: false,
                },
              ],
            },
          ];
        if (rest === "/tickets" && method === "GET")
          return [
            200,
            list(url.searchParams.get("stage_id") === "open" ? shownRows(project.rows, url) : []),
          ];
        return undefined;
      },
    });
    return Object.assign(state, { recorded });
  }

  const controls = () => within(screen.getByRole("region", { name: "Board controls" }));
  const menu = () => within(screen.getAllByRole("menu").at(-1)!);
  /** Checks one option in a filter category, then closes the menu. */
  async function toggleFilter(category: RegExp, option: string) {
    fireEvent.keyDown(
      within(await screen.findByRole("region", { name: "Board controls" })).getByRole("button", {
        name: /^Filter tickets/,
      }),
      { key: "ArrowDown" },
    );
    fireEvent.click(await menu().findByRole("menuitem", { name: category }));
    fireEvent.click(await menu().findByRole("menuitemcheckbox", { name: option }));
    fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  }
  const paymentsBoard = () => within(screen.getByRole("region", { name: "Payments ticket board" }));
  /** Yours and Needs you are applied: the two-filter count shows, and only the matching ticket. */
  async function expectYoursAndNeedsYou() {
    await waitFor(() =>
      expect(controls().getByRole("button", { name: "Filter tickets, 2 applied" })).toBeVisible(),
    );
    await paymentsBoard().findByRole("link", { name: /Payments mine waiting/ });
    expect(paymentsBoard().queryByRole("link", { name: /Payments mine quiet/ })).toBeNull();
  }

  it("keeps Yours and Needs you through the Lead session, Back, Forward and a return by link", async () => {
    serveProjects();
    renderHome(true);
    await screen.findByRole("region", { name: "Board controls" });
    await toggleFilter(/^Owner/, "Yours");
    await toggleFilter(/^Ticket action/, "Needs you");
    await expectYoursAndNeedsYou();

    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
    const panel = await screen.findByRole("complementary", { name: "Lead chat" });
    fireEvent.click(within(panel).getByRole("link", { name: "Open full session" }));
    expect(screen.getByText("Full session page")).toBeInTheDocument();

    const history = within(screen.getByTestId("history-controls"));
    fireEvent.click(history.getByRole("button", { name: "Back once" }));
    await screen.findByRole("complementary", { name: "Lead chat" });
    expect(screen.getByTestId("location")).toHaveTextContent("needs=you");
    await expectYoursAndNeedsYou();

    fireEvent.click(history.getByRole("button", { name: "Forward once" }));
    expect(await screen.findByText("Full session page")).toBeInTheDocument();
    fireEvent.click(history.getByRole("button", { name: "Back once" }));
    await expectYoursAndNeedsYou();

    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await expectYoursAndNeedsYou();
    expect(screen.getByTestId("location")).toHaveTextContent("needs=you");

    fireEvent.keyDown(await controls().findByRole("button", { name: /^Filter tickets/ }), {
      key: "ArrowDown",
    });
    fireEvent.click(await menu().findByRole("menuitem", { name: "Clear filters" }));
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(controls().getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).not.toHaveTextContent("needs=");
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await paymentsBoard().findByRole("link", { name: /Payments mine quiet/ });
    expect(controls().getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
  });

  it("shows the defaults on a bare load without erasing a remembered choice", async () => {
    serveProjects();
    renderHome(true);
    await toggleFilter(/^Owner/, "Yours");
    await waitFor(() =>
      expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible(),
    );
    cleanup();

    renderHome(true, undefined, { reactStrictMode: true });
    await screen.findByRole("region", { name: "Board controls" });
    await paymentsBoard().findByRole("link", { name: /Payments mine quiet/ });
    expect(controls().getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();

    // The Lead chat push brings the choice back, and Back returns to the bare first entry.
    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
    await screen.findByRole("complementary", { name: "Lead chat" });
    await waitFor(() =>
      expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible(),
    );
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull(),
    );
    await paymentsBoard().findByRole("link", { name: /Payments mine quiet/ });
    expect(controls().getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await paymentsBoard().findByRole("link", { name: /Payments mine waiting/ });
    expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible();
  });

  it("restores the last explicit choice after Files, the Lead chat and Back from a bare board", async () => {
    serveProjects();
    renderHome(true);
    await screen.findByRole("region", { name: "Board controls" });
    // Opening and closing Files replaces the bare first entry, so Back returns to a bare entry.
    fireEvent.click(screen.getByRole("tab", { name: "Files" }));
    await screen.findByRole("tabpanel", { name: "Files" });
    fireEvent.click(screen.getByRole("tab", { name: "Files" }));
    await waitFor(() => expect(screen.queryByRole("tabpanel", { name: "Files" })).toBeNull());
    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
    await screen.findByRole("complementary", { name: "Lead chat" });
    await toggleFilter(/^Owner/, "Yours");
    await waitFor(() =>
      expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible(),
    );
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull(),
    );
    await paymentsBoard().findByRole("link", { name: /Payments mine quiet/ });
    expect(controls().getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await paymentsBoard().findByRole("link", { name: /Payments mine waiting/ });
    expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible();
    expect(screen.queryByRole("complementary", { name: "Lead chat" })).toBeNull();
    expect(screen.getByTestId("location")).not.toHaveTextContent("session=");

    fireEvent.click(await screen.findByRole("button", { name: "Lead chat" }));
    await screen.findByRole("complementary", { name: "Lead chat" });
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    await screen.findByText("Elsewhere");
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    expect(await screen.findByRole("complementary", { name: "Lead chat" })).toBeVisible();
    await paymentsBoard().findByRole("link", { name: /Payments mine waiting/ });
    expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("session=lead-1");
  });

  it("keeps the saved choice when a filtered link names an owner the viewer can't use", async () => {
    serveProjects();
    renderHome(true);
    await toggleFilter(/^Ticket action/, "Needs you");
    await waitFor(() =>
      expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible(),
    );
    // A link's own filters, which name an owner this viewer can't filter by, are not a choice.
    fireEvent.click(screen.getByRole("link", { name: "Open filtered link" }));
    await waitFor(() => expect(screen.getByTestId("location")).not.toHaveTextContent("owner="));

    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await paymentsBoard().findByRole("link", { name: /Payments mine waiting/ });
    expect(paymentsBoard().queryByRole("link", { name: /Payments mine quiet/ })).toBeNull();
    expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible();
  });

  it("keeps the saved choice and shows defaults when Back lands on an owner the viewer lost", async () => {
    // Sam can be filtered by while the owner link is opened, and not after handoffs are off.
    const state = serveProjects({ handoffs: true, level: LEVEL_MANAGE });
    const client = renderHome(true);
    await toggleFilter(/^Ticket action/, "Needs you");
    await waitFor(() =>
      expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible(),
    );
    fireEvent.click(screen.getByRole("link", { name: "Open owner link" }));
    await paymentsBoard().findByRole("link", { name: /Payments Sam quiet/ });

    state.handoffs = false;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    // Back lands on the owner entry, where the board now drops the owner it can't filter by.
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
    );
    await waitFor(() => expect(screen.getByTestId("location")).not.toHaveTextContent("owner="));
    await paymentsBoard().findByRole("link", { name: /Payments mine quiet/ });
    expect(screen.getByTestId("location")).not.toHaveTextContent("needs=");
    expect(controls().getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await paymentsBoard().findByRole("link", { name: /Payments mine waiting/ });
    expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible();
  });

  it("does not restore another viewer's saved choice when the viewer switches on a bare arrival", async () => {
    const LEE = "lee@example.test";
    // Guards saved owners across viewer permissions; missed because both viewers had the same permissions.
    const state = serveProjects({ handoffs: true, level: LEVEL_READ });
    const savedKey = ticketFilterStorageKey(PROJECT_ID, LEE);
    writeSavedTicketFilters(savedKey, { owners: [SAM] });
    const client = renderHome(true);
    await screen.findByRole("region", { name: "Board controls" });
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await paymentsBoard().findByRole("link", { name: /Payments mine quiet/ });
    const cachedSettings = client.getQueryData<FactorySettings>(factoryKeys.settings(PROJECT_ID));
    expect(cachedSettings?.permission_level).toBe(LEVEL_READ);
    expect(readSavedTicketFilters(savedKey)).toEqual({ owners: [SAM] });

    // Switch to the Manager with a saved choice, without navigating or replacing the client.
    let releaseSettings = () => {};
    state.level = LEVEL_MANAGE;
    state.settingsReady = new Promise<void>((resolve) => {
      releaseSettings = resolve;
    });
    act(() => {
      identity.owner = LEE;
      for (const listener of identity.listeners) listener();
    });
    await paymentsBoard().findByRole("link", { name: /Payments mine quiet/ });
    expect(controls().getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).not.toHaveTextContent("owner=");
    expect(client.getQueryData(factoryKeys.settings(PROJECT_ID))).toBe(cachedSettings);
    expect(readSavedTicketFilters(savedKey)).toEqual({ owners: [SAM] });

    releaseSettings();
    await waitFor(() =>
      expect(
        client.getQueryData<FactorySettings>(factoryKeys.settings(PROJECT_ID))?.permission_level,
      ).toBe(LEVEL_MANAGE),
    );
    expect(readSavedTicketFilters(savedKey)).toEqual({ owners: [SAM] });
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await paymentsBoard().findByRole("link", { name: /Payments Sam quiet/ });
    expect(paymentsBoard().queryByRole("link", { name: /Payments mine quiet/ })).toBeNull();
    expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent("owner=sam%40example.test");
  });

  it("starts another project clean and keeps the first project's filters for its return", async () => {
    serveProjects();
    renderHome(true);
    await screen.findByRole("region", { name: "Board controls" });
    await toggleFilter(/^Owner/, "Yours");
    await waitFor(() =>
      expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible(),
    );

    fireEvent.click(screen.getByRole("link", { name: "Open Ledger" }));
    const ledgerBoard = within(await screen.findByRole("region", { name: "Ledger ticket board" }));
    await ledgerBoard.findByRole("link", { name: /Ledger mine waiting/ });
    expect(controls().getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).not.toHaveTextContent("owner=");

    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await paymentsBoard().findByRole("link", { name: /Payments mine waiting/ });
    expect(paymentsBoard().queryByRole("link", { name: /Payments Sam quiet/ })).toBeNull();
    expect(controls().getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible();
  });

  it("doesn't re-read a page that waited on a window before its filter changed", async () => {
    const { recorded } = serveProjects();
    // A refusal opens a three-second window before the board loads, so the first page waits.
    await observeServerResponse(() =>
      Promise.resolve(
        new Response("{}", {
          status: 429,
          headers: { "content-type": "application/json", "Retry-After": "3" },
        }),
      ),
    );
    renderHome(true, "/projects/Payments", { banner: true });
    await screen.findByRole("region", { name: "Payments ticket board" });
    await paymentsBoard().findByRole("link", { name: /Payments mine quiet/ });
    const openReads = () =>
      recorded.filter(
        (request) =>
          request.path.startsWith(`/v1/projects/${PROJECT_ID}/read-state`) &&
          request.path.includes("stage_id=open"),
      ).length;
    expect(openReads()).toBe(0);

    // The filter changes while the page still waits; the filtered view reads no markers.
    await toggleFilter(/^Ticket action/, "Needs you");
    await paymentsBoard().findByRole("link", { name: /Payments mine waiting/ });
    expect(paymentsBoard().queryByRole("link", { name: /Payments mine quiet/ })).toBeNull();

    // A sentinel registered after the filtered lane's recovery runs once the window's pass has
    // gone through it; the unfiltered page must not have been read by then.
    const passRan = new Promise<void>((resolve) => {
      const unregister = registerRateLimitRecovery(async () => {
        unregister();
        resolve();
        return false;
      });
    });
    await passRan;
    expect(openReads()).toBe(0);
  }, 15_000);
});

describe("Factory project tools", () => {
  it("shows the project tools as a rail only on Factory boards", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true);
    const rail = await screen.findByRole("tablist", { name: "Project tools" });
    expect(rail).toHaveAttribute("aria-orientation", "vertical");
    expect(
      within(rail)
        .getAllByRole("tab")
        .map((tab) => tab.getAttribute("aria-label")),
    ).toEqual(["Files", "Team"]);
  });

  it("has no tool rail on the sessions board", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(false);
    expect(await screen.findByTestId("sessions-board")).toBeInTheDocument();
    expect(screen.queryByRole("tablist", { name: "Project tools" })).toBeNull();
    expect(screen.queryByRole("tab")).toBeNull();
  });

  it("opens Files and Team from the rail, and selecting the open tab closes it", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true);
    const files = await screen.findByRole("tab", { name: "Files" });
    fireEvent.click(files);
    const filesPanel = await screen.findByRole("tabpanel", { name: "Files" });
    expect(files).toHaveAttribute("aria-selected", "true");
    expect(files).toHaveAttribute("aria-controls", filesPanel.id);
    expect(within(filesPanel).getByRole("region", { name: "Project files" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("tool=files");
    // Files takes Escape before the app's other Escape keys; Team leaves it to a ticket's chat.
    expect(filesPanel).toHaveAttribute("data-escape-owner");

    const team = screen.getByRole("tab", { name: "Team" });
    fireEvent.click(team);
    expect(screen.queryByRole("tabpanel", { name: "Files" })).toBeNull();
    const teamPanel = await screen.findByRole("tabpanel", { name: "Team" });
    expect(team).toHaveAttribute("aria-controls", teamPanel.id);
    // Opened here, the panel's heading takes focus.
    expect(within(teamPanel).getByRole("heading", { name: "Team" })).toHaveFocus();
    expect(teamPanel).not.toHaveAttribute("data-escape-owner");
    expect(files).toHaveAttribute("aria-selected", "false");
    expect(screen.getByTestId("location")).toHaveTextContent("tool=team");
    expect(screen.getByTestId("location")).not.toHaveTextContent("tool=files");

    fireEvent.click(team);
    expect(screen.queryByRole("tabpanel")).toBeNull();
    expect(team).toHaveAttribute("aria-selected", "false");
    expect(screen.getByTestId("location")).not.toHaveTextContent("tool=");
  });

  it("opens an old view=files link in the Files tool with its folder, in place", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true, "/projects/Payments?view=files&folder=design%2Fresearch");
    const files = await screen.findByRole("tabpanel", { name: "Files" });
    expect(within(files).getByRole("button", { name: "/ research" })).toBeInTheDocument();
    // The rewrite replaces the URL after the first render, so the check waits for it.
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "tool=files&folder=design%2Fresearch",
      ),
    );
    expect(screen.getByTestId("location")).not.toHaveTextContent("view=");
  });

  it("keeps an open ticket and its chat when the Team tool opens and closes", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&chat=lead-1`);
    expect(await screen.findByTestId("project-session-panel")).toHaveTextContent(
      "Chat with lead-1",
    );
    fireEvent.click(screen.getByRole("tab", { name: "Team" }));
    expect(await screen.findByRole("tabpanel", { name: "Team" })).toBeInTheDocument();
    expect(screen.getByTestId("project-session-panel")).toHaveTextContent("Chat with lead-1");
    expect(screen.getByRole("complementary", { name: "Ticket" })).toBeInTheDocument();
    expect(screen.getByRole("complementary", { name: "Ticket" })).not.toHaveAttribute("inert");

    fireEvent.click(screen.getByRole("tab", { name: "Team" }));
    expect(screen.queryByRole("tabpanel")).toBeNull();
    expect(screen.getByTestId("project-session-panel")).toHaveTextContent("Chat with lead-1");
    expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);
    expect(screen.getByTestId("location")).toHaveTextContent("chat=lead-1");

    // Beside a ticket on desktop, Escape closes the chat first and leaves Team open.
    fireEvent.click(screen.getByRole("tab", { name: "Team" }));
    await screen.findByRole("tabpanel", { name: "Team" });
    fireEvent.keyDown(document.body, { key: "Escape" });
    await waitFor(() => expect(screen.getByTestId("location")).not.toHaveTextContent("chat="));
    expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);
    expect(screen.getByRole("tabpanel", { name: "Team" })).toBeInTheDocument();
  });

  it("hides Files behind an open ticket until the ticket closes", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, `/projects/Payments?tool=files&ticket=${TICKET_ID}`);
    const ticketPanel = await screen.findByTestId("factory-ticket-panel");
    expect(screen.queryByRole("tabpanel", { name: "Files" })).toBeNull();
    expect(screen.getByRole("tab", { name: "Files" })).toHaveAttribute("aria-selected", "false");
    fireEvent.click(within(ticketPanel).getByRole("button", { name: "Close ticket" }));
    expect(await screen.findByRole("tabpanel", { name: "Files" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Files" })).toHaveAttribute("aria-selected", "true");
  });

  it("closes the open ticket when the rail opens Files", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`);
    await screen.findByTestId("factory-ticket-panel");
    fireEvent.click(screen.getByRole("tab", { name: "Files" }));
    expect(await screen.findByRole("tabpanel", { name: "Files" })).toBeInTheDocument();
    expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
    expect(screen.getByTestId("location")).not.toHaveTextContent("ticket=");
  });

  it("moves the open folder up when its placeholder is removed while Files is open", async () => {
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) => {
        if (path !== `/v1/projects/${PROJECT_ID}/files/folders`) return undefined;
        if (method === "DELETE") return [200, { deleted: true }];
        return [200, { data: [{ path: "design/notes", created_at: 0 }], next_cursor: null }];
      },
    });
    renderHome(true, "/projects/Payments?tool=files&folder=design%2Fnotes");
    fireEvent.click(await screen.findByRole("button", { name: "Remove folder" }));
    await waitFor(() => {
      const location = new URL(screen.getByTestId("location").textContent!, "https://example.test");
      expect(location.searchParams.get("folder")).toBe("design");
    });
    expect(screen.getByRole("tabpanel", { name: "Files" })).toBeInTheDocument();
  });

  it("closes the open tool on Escape and returns focus to its tab", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true);
    fireEvent.click(await screen.findByRole("tab", { name: "Team" }));
    const panel = await screen.findByRole("tabpanel", { name: "Team" });
    const heading = within(panel).getByRole("heading", { name: "Team" });
    await waitFor(() => expect(heading).toHaveFocus());
    fireEvent.keyDown(heading, { key: "Escape" });
    expect(screen.queryByRole("tabpanel")).toBeNull();
    expect(screen.getByRole("tab", { name: "Team" })).toHaveFocus();
  });

  it("moves focus along the rail with the arrow keys, Home and End, and opens on activation", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true);
    const files = await screen.findByRole("tab", { name: "Files" });
    const team = screen.getByRole("tab", { name: "Team" });
    expect(files).toHaveAttribute("tabindex", "0");
    expect(team).toHaveAttribute("tabindex", "-1");
    act(() => files.focus());
    fireEvent.keyDown(files, { key: "ArrowDown" });
    expect(team).toHaveFocus();
    expect(team).toHaveAttribute("tabindex", "0");
    expect(files).toHaveAttribute("tabindex", "-1");
    fireEvent.keyDown(team, { key: "ArrowDown" });
    expect(files).toHaveFocus();
    fireEvent.keyDown(files, { key: "ArrowUp" });
    expect(team).toHaveFocus();
    fireEvent.keyDown(team, { key: "Home" });
    expect(files).toHaveFocus();
    fireEvent.keyDown(files, { key: "End" });
    expect(team).toHaveFocus();
    // Arrows only move focus; a tool opens when its tab is activated.
    expect(screen.queryByRole("tabpanel")).toBeNull();
    fireEvent.click(team);
    expect(await screen.findByRole("tabpanel", { name: "Team" })).toBeInTheDocument();
  });

  it("saves the tool panel's width when resized from the keyboard, and the header keeps clear of it", async () => {
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1200);
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, "/projects/Payments?tool=team");
    const separator = await screen.findByRole("separator", { name: "Resize project tools panel" });
    const initialWidth = Number(separator.getAttribute("aria-valuenow"));
    fireEvent.keyDown(separator, { key: "ArrowLeft" });
    expect(separator).toHaveAttribute("aria-valuenow", String(initialWidth + 20));
    expect(screen.getByRole("tabpanel", { name: "Team" })).toHaveStyle({
      width: `${initialWidth + 20}px`,
    });
    expect(readPanelSizePreference("factoryProjectToolPanelWidthPx")).toBe(initialWidth + 20);
    // The shell header ends where the full-height column of panel and tab rail begins.
    expect(useProjectToolsColumnStore.getState().width).toBe(
      `calc(${initialWidth + 20}px + 3.25rem)`,
    );
    fireEvent.keyDown(separator, { key: "Home" });
    expect(readPanelSizePreference("factoryProjectToolPanelWidthPx")).toBe(320);
    fireEvent.click(
      within(screen.getByRole("tabpanel")).getByRole("button", { name: "Close team" }),
    );
    expect(useProjectToolsColumnStore.getState().width).toBe("calc(0px + 3.25rem)");
    cleanup();
    expect(useProjectToolsColumnStore.getState().width).toBeNull();
  });

  it("drags the ticket's edge beside Team without a jump, and saves the width it tracks", async () => {
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    // The row ends at the rail, and Team fills its right edge. The board and ticket end where
    // Team begins, so only the ticket's own container leaves Team out.
    const ROW_WIDTH_PX = 1600;
    const TOOL_WIDTH_PX = 448;
    const rightEdge = (element: HTMLElement) => {
      if (element.querySelector('[role="tabpanel"][aria-label="Team"]')) return ROW_WIDTH_PX;
      return element.querySelector('[aria-label="Ticket"]') ? ROW_WIDTH_PX - TOOL_WIDTH_PX : 0;
    };
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return rightEdge(this);
    });
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement,
    ) {
      return { left: 0, right: rightEdge(this) } as DOMRect;
    });
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&tool=team`);
    const ticketPanel = await screen.findByRole("complementary", { name: "Ticket" });
    const team = await screen.findByRole("tabpanel", { name: "Team" });
    const ticketEdge = screen.getByRole("separator", { name: "Resize ticket panel" });
    const toolEdge = screen.getByRole("separator", { name: "Resize project tools panel" });
    expect(toolEdge).toHaveAttribute("aria-valuenow", String(TOOL_WIDTH_PX));
    const ticketWidth = Number(ticketEdge.getAttribute("aria-valuenow"));
    const ticketLeft = ROW_WIDTH_PX - TOOL_WIDTH_PX - ticketWidth;
    fireEvent.pointerDown(ticketEdge, { button: 0, pointerId: 1, clientX: ticketLeft });
    fireEvent.pointerMove(document, { pointerId: 1, buttons: 1, clientX: ticketLeft - 20 });
    expect(ticketEdge).toHaveAttribute("aria-valuenow", String(ticketWidth + 20));
    expect(ticketPanel).toHaveStyle({ width: `${ticketWidth + 20}px` });
    fireEvent.pointerUp(document, { pointerId: 1, clientX: ticketLeft - 20 });
    expect(readPanelSizePreference("factoryTicketPanelWidthPx")).toBe(ticketWidth + 20);
    expect(toolEdge).toHaveAttribute("aria-valuenow", String(TOOL_WIDTH_PX));
    expect(team).toHaveStyle({ width: `${TOOL_WIDTH_PX}px` });
    // A wide row keeps the ticket beside Team, and leaves Escape to the ticket and its chat.
    expect(ticketPanel).toBeVisible();
    expect(ticketPanel).not.toHaveAttribute("inert");
    expect(team).not.toHaveAttribute("data-escape-owner");
  });

  it("lets Team take the ticket's place on a row too narrow for both beside the board", async () => {
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    // Below the board, ticket and tool minimums combined (320 + 360 + 320).
    const ROW_WIDTH_PX = 828;
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this.querySelector('[role="tabpanel"], [aria-label="Ticket"]') ? ROW_WIDTH_PX : 0;
    });
    const recorded = serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    // Warm caches render the ticket and its activity before the row is first measured.
    const client = renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`);
    const warmTicket = await screen.findByTestId("factory-ticket-panel");
    expect(await within(warmTicket).findByText("It loops after sign-in.")).toBeInTheDocument();
    await waitFor(() =>
      expect(recorded.some((request) => request.path.endsWith("/seen"))).toBe(true),
    );
    cleanup();
    const reopened = recorded.length;
    const activity = () =>
      recorded
        .slice(reopened)
        .filter((request) => request.path.includes("/events") || request.path.endsWith("/seen"));
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&tool=team`, { client });
    const team = await screen.findByRole("tabpanel", { name: "Team" });
    // The ticket stays mounted, but hidden and out of reach, so the board keeps its room.
    const ticketPanel = screen.getByTestId("factory-ticket-panel").closest("aside");
    await waitFor(() => expect(ticketPanel).not.toBeVisible());
    expect(ticketPanel).toHaveAttribute("inert");
    // Nor is its activity read or marked seen, even before the row is measured.
    expect(within(ticketPanel!).getByText("It loops after sign-in.")).toBeInTheDocument();
    expect(activity()).toEqual([]);
    // Covering the inert ticket, Team owns Escape, so a covered chat's approval can't take it.
    expect(team).toHaveAttribute("data-escape-owner");
    // Escape closes Team first, and the ticket comes back where it was.
    fireEvent.keyDown(document.body, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull());
    expect(team).not.toBeInTheDocument();
    expect(ticketPanel).toBeVisible();
    expect(ticketPanel).not.toHaveAttribute("inert");
    expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);
    await waitFor(() => expect(activity()).not.toEqual([]));
    // Opening Team again covers the ticket, but a ticket opened after Team closes it instead,
    // from New ticket or a card.
    const toolInUrl = () =>
      new URL(screen.getByTestId("location").textContent!, "https://example.test").searchParams.get(
        "tool",
      );
    fireEvent.click(screen.getByRole("tab", { name: "Team" }));
    await screen.findByRole("tabpanel", { name: "Team" });
    await waitFor(() => expect(ticketPanel).not.toBeVisible());
    fireEvent.click(screen.getByRole("button", { name: /New ticket/ }));
    await waitFor(() => expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull());
    expect(toolInUrl()).toBeNull();
    expect(screen.getByRole("region", { name: "New ticket" })).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Title" })).toHaveFocus();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("tab", { name: "Team" }));
    await screen.findByRole("tabpanel", { name: "Team" });
    fireEvent.click(screen.getByRole("link", { name: /Fix the login redirect/ }));
    await waitFor(() => expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull());
    expect(toolInUrl()).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);
    const openedPanel = screen.getByRole("complementary", { name: "Ticket" });
    expect(openedPanel).toBeVisible();
    expect(openedPanel).not.toHaveAttribute("inert");
    // An expanded ticket already hides the board, so it stays beside Team on the same row.
    fireEvent.click(
      within(screen.getByTestId("factory-ticket-panel")).getByRole("button", {
        name: "Expand ticket",
      }),
    );
    fireEvent.click(screen.getByRole("tab", { name: "Team" }));
    expect(await screen.findByRole("tabpanel", { name: "Team" })).toBeVisible();
    expect(openedPanel).toBeVisible();
    expect(openedPanel).not.toHaveAttribute("inert");
  });

  it("opens any active team member beside the board and keeps full-session links", async () => {
    const user = userEvent.setup();
    serve({
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: serveRoster(
        rosterIdentity({ id: "designer", name: "Designer", active_session_id: "designer-1" }),
        rosterIdentity({ id: "reviewer", name: "Reviewer" }),
        rosterIdentity({
          id: "archivist",
          name: "Archivist",
          active_session_id: "archivist-1",
          retired: { retired_at: 1_700_000_200, reason: "Work moved" },
        }),
      ),
    });
    renderHome(true, "/projects/Payments?tool=team");
    let panel = await screen.findByRole("tabpanel", { name: "Team" });
    let members = await within(panel).findByRole("list", { name: "Team members" });
    // A page loaded with Team open leaves focus where it was.
    expect(within(panel).getByRole("heading", { name: "Team" })).not.toHaveFocus();
    expect(within(members).getAllByRole("listitem")).toHaveLength(3);
    expect(within(members).getByRole("link", { name: "Lead" })).toHaveAttribute(
      "href",
      "/c/lead-1",
    );
    // Team origin belongs to this opening only. Toggling Team's Lead closed while its
    // rail trigger keeps focus must not redirect a later rail opening back to Team.
    fireEvent.click(within(members).getByRole("link", { name: "Lead" }));
    await screen.findByRole("complementary", { name: "Lead chat" });
    const railLead = screen.getByRole("button", { name: "Lead chat" });
    railLead.focus();
    fireEvent.click(railLead);
    await waitFor(() => expect(screen.queryByRole("complementary")).toBeNull());
    expect(railLead).toHaveFocus();
    fireEvent.click(railLead);
    const leadComposer = await screen.findByRole("textbox", { name: "Message" });
    fireEvent.keyDown(leadComposer, { key: "Escape" });
    await waitFor(() => expect(railLead).toHaveFocus());

    fireEvent.click(screen.getByRole("tab", { name: "Team" }));
    panel = await screen.findByRole("tabpanel", { name: "Team" });
    members = within(panel).getByRole("list", { name: "Team members" });
    const designer = within(members).getByRole("link", { name: "Designer" });
    expect(designer).toHaveAttribute("href", "/c/designer-1");
    expect(within(members).getByText("Reviewer").closest("li")).toHaveTextContent("No session");
    expect(within(members).queryByText("Archivist")).toBeNull();
    // A plain click keeps the board in place and opens this member's session. The href remains
    // the normal full-session target for modified clicks and browser link actions.
    expect(fireEvent.click(designer, { ctrlKey: true })).toBe(true);
    expect(screen.getByTestId("location")).toHaveTextContent("?tool=team");
    expect(screen.queryByRole("complementary")).toBeNull();
    designer.focus();
    await user.keyboard("{Enter}");
    const designerPanel = await screen.findByRole("complementary", { name: "Designer chat" });
    expect(designerPanel).toHaveFocus();
    expect(screen.getByTestId("factory-ticket-board")).toBeVisible();
    expect(screen.getByTestId("project-session-panel")).toHaveTextContent("Designer");
    expect(screen.getByTestId("location")).toHaveTextContent("?session=designer-1");
    expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull();
    // Back restores the Team surface that opened the session.
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByRole("button", { name: "Back once" }),
    );
    panel = await screen.findByRole("tabpanel", { name: "Team" });
    expect(screen.queryByRole("complementary", { name: "Designer chat" })).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent("?tool=team");
    await waitFor(() => expect(within(panel).getByRole("heading", { name: "Team" })).toHaveFocus());
    // Closing directly returns to the Team tab when there is no Team panel to focus.
    members = within(panel).getByRole("list", { name: "Team members" });
    fireEvent.click(within(members).getByRole("link", { name: "Designer" }));
    const session = await screen.findByRole("complementary", { name: "Designer chat" });
    fireEvent.click(within(session).getByRole("button", { name: "Close panel" }));
    await waitFor(() =>
      expect(screen.queryByRole("complementary", { name: "Designer chat" })).toBeNull(),
    );
    await waitFor(() => expect(screen.getByRole("tab", { name: "Team" })).toHaveFocus());
    fireEvent.click(screen.getByRole("tab", { name: "Team" }));
    panel = await screen.findByRole("tabpanel", { name: "Team" });
    members = within(panel).getByRole("list", { name: "Team members" });
    // A member with no session opens at that member in Rules → Agent teams.
    fireEvent.click(within(members).getByRole("button", { name: /^Reviewer/ }));
    const reviewer = await screen.findByTestId("factory-team-editor");
    expect(screen.getByRole("heading", { name: "Agent teams" })).toHaveFocus();
    expect(await within(reviewer).findByRole("textbox", { name: "Name" })).toHaveValue("Reviewer");
    expect(screen.getByTestId("location")).toHaveTextContent(
      "tab=rules&rules_section=team&team_member=reviewer",
    );
    // Opened from the Team panel, not a chat's team card, the editor has no Back to a chat.
    expect(screen.queryByRole("button", { name: /^Back to/ })).toBeNull();
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByText("Back once", {
        selector: "button",
      }),
    );
    panel = await screen.findByRole("tabpanel", { name: "Team" });
    // Edit team sits in the panel's header, beside its title and close button.
    const editTeam = within(panel).getByRole("button", { name: "Edit team" });
    expect(within(panel).getByRole("heading", { name: "Team" }).parentElement).toContainElement(
      editTeam,
    );
    fireEvent.click(editTeam);
    const lead = await screen.findByTestId("factory-team-editor");
    expect(await within(lead).findByRole("textbox", { name: "Charter" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).not.toHaveTextContent("team_member=");
  });

  it("reveals Agent teams when a phone ticket was behind the Team tool", async () => {
    viewport.phone = true;
    mockProjectFolderMenu();
    serve({
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: serveRoster(),
    });
    try {
      renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&tool=team`, {
        factoryAvailable: true,
      });
      const panel = await screen.findByRole("tabpanel", { name: "Team" });
      fireEvent.click(within(panel).getByRole("button", { name: "Edit team" }));
      expect(await screen.findByRole("heading", { name: "Agent teams" })).toBeVisible();
      const location = screen.getByTestId("location");
      expect(location).toHaveTextContent("tab=rules&rules_section=team");
      expect(location).not.toHaveTextContent("ticket=");
      expect(location).not.toHaveTextContent("tool=team");
    } finally {
      viewport.phone = false;
    }
  });

  it("keeps keyboard focus on a Team session opened beside a ticket", async () => {
    const user = userEvent.setup();
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: serveRoster(
        rosterIdentity({ id: "designer", name: "Designer", active_session_id: "designer-1" }),
      ),
    });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&tool=team`);
    const team = await screen.findByRole("tabpanel", { name: "Team" });
    const designer = await within(team).findByRole("link", { name: "Designer" });
    await within(screen.getByTestId("factory-ticket-board")).findByRole("link", {
      name: /Fix the login redirect/,
    });

    designer.focus();
    await user.keyboard("{Enter}");

    expect(await screen.findByRole("complementary", { name: "Designer chat" })).toHaveFocus();
  });

  /**
   * The roster (the Lead, then *roles*) with *initial* as the ordered reviewers (none for an
   * older server), and writes.
   */
  function serveReviewers(
    initial: string[] | undefined,
    roles: Record<string, unknown>[] = [{ id: "reviewer", name: "Reviewer" }],
  ) {
    const roster = serveRoster(...roles);
    let ids = initial;
    return {
      written: () => ids,
      override: (method: string, path: string, body: unknown): Reply | undefined => {
        if (method === "PUT" && path === `/v1/projects/${PROJECT_ID}/factory/reviewer`) {
          ids = (body as { identity_ids: string[] }).identity_ids;
          return [200, { identity_id: ids[0] ?? null, identity_ids: ids }];
        }
        const reply = roster(method, path);
        return (
          reply && [
            reply[0],
            { ...(reply[1] as object), ...(ids && { reviewer_identity_ids: ids }) },
          ]
        );
      },
    };
  }

  /** Chooses the Reviewer in Agent teams, then returns to the Team panel. */
  async function chooseReviewer(dialog: HTMLElement, written: () => string[] | undefined) {
    fireEvent.pointerDown(within(dialog).getByRole("combobox", { name: "Add reviewer" }), {
      button: 0,
      pointerType: "mouse",
    });
    fireEvent.click(await screen.findByRole("option", { name: "Reviewer" }));
    await waitFor(() => expect(written()).toEqual(["reviewer"]));
    fireEvent.click(
      within(screen.getByTestId("history-controls")).getByText("Back once", {
        selector: "button",
      }),
    );
    await waitFor(() => expect(screen.queryByTestId("factory-team-editor")).toBeNull());
  }

  it("tracks prompts on current shared team sessions even with Team closed", async () => {
    const designer = { id: "designer", name: "Designer", active_session_id: "designer-1" };
    const roster = serveRoster(designer);
    let detailStatus = 200;
    const requests = serve({
      owned: false,
      level: LEVEL_READ,
      override: (method, path) =>
        path === "/v1/sessions/designer-1"
          ? [
              detailStatus,
              {
                id: "designer-1",
                project_id: PROJECT_ID,
                updated_at: 1_700_000_001,
                pending_elicitations: [{}],
              },
            ]
          : roster(method, path),
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const key = ["project-sessions", "Payments"];
    function update(lead: number, design: number) {
      client.setQueryData(key, {
        pages: [
          sessionRowsPage([
            wireListRow("lead-1", {
              project_id: PROJECT_ID,
              status: "running",
              pending_elicitations_count: lead,
            }),
            wireListRow("designer-1", {
              project_id: PROJECT_ID,
              pending_elicitations_count: design,
            }),
            wireListRow("designer-2", { project_id: "other", pending_elicitations_count: 1 }),
          ]),
        ],
        pageParams: [undefined],
      });
    }
    // The session list arrives after a cold start without a session, ticket or open tool.
    expect(client.getQueryCache().getAll()).toHaveLength(0);
    renderHome(false, "/projects/Payments", { client, factoryAvailable: true });
    update(2, 1);
    const stop = new QueryObserver(client, { queryKey: key, staleTime: Infinity }).subscribe(
      () => {},
    );
    const team = await screen.findByRole("tab", { name: "Team: Needs response" });
    const dot = () => within(team).queryByTestId("attention-dot");
    expect(dot()).toBeVisible();
    expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull();
    expect(
      requests.filter(({ path }) => path.startsWith(`/v1/projects/${PROJECT_ID}/identities`)),
    ).toHaveLength(1);
    act(() => update(1, 0));
    await act(async () => {
      await client
        .fetchQuery({
          queryKey: key,
          staleTime: 0,
          queryFn: () => Promise.reject(new Error("Temporarily unavailable")),
        })
        .catch(() => {});
    });
    expect(dot()).toBeVisible();
    act(() => update(1, 0));
    fireEvent.click(team);
    // The row's description names the session's harness and environment, then its status.
    expect(await screen.findByRole("link", { name: "Lead" })).toHaveAccessibleDescription(
      "Harness: Wire Agent. Environment: Unknown. Needs response",
    );
    expect(dot()).toBeVisible();
    fireEvent.click(team);
    act(() => update(0, 0));
    expect(dot()).toBeNull();
    // A newer authorized read reports a prompt before the list catches up.
    const readDesigner = () =>
      client.fetchQuery({
        queryKey: ["conversation-backfill", "designer-1"],
        queryFn: () => fetchConversationById("designer-1", client),
      });
    await act(readDesigner);
    expect(dot()).toBeVisible();
    act(() => update(0, 1));
    async function failDetailRead(status: number) {
      detailStatus = status;
      await act(async () => {
        await expect(readDesigner()).rejects.toThrow(String(status));
      });
      expect(dot()).toBeNull();
    }
    await failDetailRead(403);
    await failDetailRead(503);
    // Removing the Lead rebuilds the roster while the refused role still has a stale list row.
    act(() => {
      client.setQueryData(factoryKeys.identities(PROJECT_ID), { data: [rosterIdentity(designer)] });
    });
    await waitFor(() => expect(screen.queryByRole("button", { name: "Lead chat" })).toBeNull());
    expect(dot()).toBeNull();
    detailStatus = 200;
    await act(readDesigner);
    expect(dot()).toBeVisible();
    const replacement = serveRoster({ ...designer, active_session_id: "designer-2" });
    act(() => {
      client.setQueryData(
        factoryKeys.identities(PROJECT_ID),
        replacement("GET", `/v1/projects/${PROJECT_ID}/identities`)![1],
      );
    });
    await waitFor(() => expect(dot()).toBeNull());
    stop();
  });

  // Choosing through the standard menu must clear the board’s missing-reviewer warning.
  it("marks Team when a review stage exists, focuses its Reviewer section, and clears once chosen", async () => {
    const reviewers = serveReviewers([]);
    serve({
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      extraSettings: () => ({
        review_stage: "agent-review",
        stages: {
          stages: [
            { id: "open", name: "Open", is_complete: false },
            { id: "agent-review", name: "Agent review", is_complete: false },
          ],
        },
      }),
      override: reviewers.override,
    });
    renderHome(true);
    const rail = await screen.findByRole("tablist", { name: "Project tools" });
    const team = await within(rail).findByRole("tab", {
      name: "Team: Reviewer not set",
    });
    expect(within(team).getByTestId("attention-dot")).toBeInTheDocument();
    fireEvent.click(team);
    const panel = await screen.findByRole("tabpanel", { name: "Team" });
    const setup = await within(panel).findByRole("region", { name: "Needs attention" });
    expect(setup).toHaveTextContent(
      "No reviewer — Set up a reviewer for tickets in the Agent review stage",
    );
    expect(within(panel).queryByRole("button", { name: "Choose reviewer" })).toBeNull();
    fireEvent.click(within(setup).getByRole("button", { name: "Set up a reviewer" }));
    // Agent teams opens on Routing, at the reviewer picker.
    const dialog = await screen.findByTestId("factory-team-editor");
    await waitFor(() =>
      expect(within(dialog).getByRole("combobox", { name: "Add reviewer" })).toHaveFocus(),
    );
    expect(within(dialog).getAllByRole("group", { name: "Reviewer" })).toHaveLength(1);
    expect(within(dialog).getByRole("group", { name: "Reviewer" })).toContainElement(
      within(dialog).getByRole("combobox", { name: "Add reviewer" }),
    );
    expect(within(dialog).queryByRole("region", { name: "Reviewer setup" })).toBeNull();
    expect(
      within(dialog).getByText("The reviewer gets each ticket when it moves to Agent review."),
    ).toBeInTheDocument();
    await chooseReviewer(dialog, reviewers.written);
    expect(await within(rail).findByRole("tab", { name: "Team" })).toBeInTheDocument();
    expect(within(rail).queryByTestId("attention-dot")).toBeNull();
    const returnedPanel = await screen.findByRole("tabpanel", { name: "Team" });
    expect(within(returnedPanel).queryByRole("region", { name: "Needs attention" })).toBeNull();
  });

  it.each([
    { viewer: "the owner, with no reviewer", owned: true, stage: "open", ids: [], marked: true },
    {
      viewer: "the owner, with an unresolved stage",
      owned: true,
      stage: "missing",
      ids: [],
      marked: true,
    },
    {
      viewer: "the owner, with a reviewer",
      owned: true,
      stage: "open",
      ids: ["reviewer"],
      marked: false,
    },
    {
      viewer: "the owner, with no review stage",
      owned: true,
      stage: null,
      ids: [],
      marked: false,
    },
    {
      viewer: "the owner, on a server without review_stage",
      owned: true,
      stage: undefined,
      ids: [],
      marked: false,
    },
    {
      viewer: "the owner, with an empty review stage",
      owned: true,
      stage: "",
      ids: [],
      marked: false,
    },
    {
      viewer: "a Manager (no setup notice)",
      owned: false,
      stage: "open",
      ids: [],
      marked: false,
    },
    {
      viewer: "the owner, on a server without reviewers",
      owned: true,
      stage: "open",
      ids: undefined,
      marked: false,
    },
    {
      viewer: "the owner of a new project, with no mandate and only the Lead",
      owned: true,
      stage: "open",
      ids: [],
      mandate: "",
      roles: [],
      marked: false,
    },
    {
      viewer: "the owner, with a mandate and only the Lead",
      owned: true,
      stage: "open",
      ids: [],
      roles: [],
      marked: true,
    },
  ])("marks Team for $viewer: $marked", async ({ owned, stage, ids, mandate, roles, marked }) => {
    const recorded = serve({
      owned,
      level: LEVEL_MANAGE,
      mandate,
      extraSettings: () => ({
        ...(stage !== undefined && { review_stage: stage }),
      }),
      override: serveReviewers(ids, roles).override,
    });
    renderHome(true);
    const rail = await screen.findByRole("tablist", { name: "Project tools" });
    await screen.findByTestId("factory-ticket-board");
    // Lead discovery and reviewer setup share one current roster read.
    await waitFor(() =>
      expect(recorded.filter(({ path }) => path.includes("/identities"))).toHaveLength(1),
    );
    fireEvent.click(within(rail).getByRole("tab", { name: /^Team/ }));
    const panel = await screen.findByRole("tabpanel", { name: "Team" });
    await within(panel).findByRole("list", { name: "Team members" });
    const name = marked ? "Team: Reviewer not set" : "Team";
    expect(within(rail).getByRole("tab", { name })).toBeInTheDocument();
    expect(within(rail).queryAllByTestId("attention-dot")).toHaveLength(marked ? 1 : 0);
    expect(within(panel).queryByRole("region", { name: "Needs attention" }) !== null).toBe(marked);
    if (stage === "missing") {
      expect(within(panel).getByRole("region", { name: "Needs attention" })).toHaveTextContent(
        "No reviewer — Set up a reviewer for tickets in the review stage",
      );
    }
  });

  it("opens Team from a phone header button until a reviewer is chosen, keeping the menu unmarked", async () => {
    viewport.phone = true;
    const reviewers = serveReviewers([]);
    serve({
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      extraSettings: () => ({ review_stage: "open" }),
      override: reviewers.override,
    });
    renderHome(true, undefined, { title: true });
    const teamButton = await screen.findByRole("button", { name: "Team: Reviewer not set" });
    expect(teamButton.querySelector("svg")?.parentElement).toHaveClass(
      "size-8",
      "rounded-full",
      "bg-primary/15",
      "text-primary",
      "group-hover/button:bg-primary/20",
      "group-active/button:bg-primary/20",
    );
    const trigger = screen.getByRole("button", { name: "Project actions for Payments" });
    expect(within(trigger).queryByTestId("attention-dot")).toBeNull();
    fireEvent.pointerDown(trigger, { button: 0 });
    const team = await screen.findByRole("menuitem", {
      name: "Team: Reviewer not set",
    });
    expect(within(team).getByTestId("attention-dot")).toBeInTheDocument();
    fireEvent.click(team);
    const fromMenu = await screen.findByRole("tabpanel", { name: "Team" });
    fireEvent.click(within(fromMenu).getByRole("button", { name: "Close team" }));
    fireEvent.click(teamButton);
    const panel = await screen.findByRole("tabpanel", { name: "Team" });
    expect(screen.getByTestId("location")).toHaveTextContent("tool=team");
    expect(within(panel).getByRole("heading", { name: "Team" })).toHaveFocus();
    fireEvent.click(await within(panel).findByRole("button", { name: "Set up a reviewer" }));
    await chooseReviewer(await screen.findByTestId("factory-team-editor"), reviewers.written);
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Team: Reviewer not set" })).toBeNull(),
    );
    const cleared = await screen.findByRole("button", { name: "Project actions for Payments" });
    expect(within(cleared).queryByTestId("attention-dot")).toBeNull();
    fireEvent.pointerDown(cleared, { button: 0 });
    const item = await screen.findByRole("menuitem", { name: "Team" });
    expect(within(item).queryByTestId("attention-dot")).toBeNull();
  });

  it("doesn't read or mark a ticket's activity while a phone's tool covers it", async () => {
    viewport.phone = true;
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {
        openRename: () => undefined,
        openSettings: () => undefined,
        openDelete: () => undefined,
        onMenuOpen: () => undefined,
        onMenuClose: () => undefined,
        onCloseAutoFocus: () => undefined,
      },
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    try {
      const recorded = serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
      // No chat: only Team covers the ticket.
      renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&tool=team`, {
        factoryAvailable: true,
      });
      const team = await screen.findByRole("tabpanel", { name: "Team" });
      const coveredTicket = await screen.findByTestId("factory-ticket-panel");
      // The covered ticket has rendered, so its activity would have been read by now.
      expect(await within(coveredTicket).findByText("It loops after sign-in.")).toBeInTheDocument();
      const activity = () =>
        recorded.filter(
          (request) => request.path.includes("/events") || request.path.endsWith("/seen"),
        );
      expect(activity()).toEqual([]);
      fireEvent.click(within(team).getByRole("button", { name: "Close team" }));
      await waitFor(() =>
        expect(recorded.some((request) => request.path.endsWith("/seen"))).toBe(true),
      );
    } finally {
      viewport.phone = false;
    }
  });

  it("has no tool rail on a phone, and the project menu opens Files and Team full-screen", async () => {
    viewport.phone = true;
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {
        openRename: () => undefined,
        openSettings: () => undefined,
        openDelete: () => undefined,
        onMenuOpen: () => undefined,
        onMenuClose: () => undefined,
        onCloseAutoFocus: () => undefined,
      },
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    try {
      // A Manager also has Share in the menu, which opening a tool must not open.
      let refuseSettings = false;
      const roster = serveRoster();
      serve({
        owned: true,
        level: LEVEL_MANAGE,
        override: (method, path) =>
          refuseSettings && path === `/v1/projects/${PROJECT_ID}/factory`
            ? [500, { error: { message: "Temporary settings failure" } }]
            : roster(method, path),
      });
      const client = renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&chat=lead-1`, {
        factoryAvailable: true,
      });
      const board = await screen.findByTestId("factory-ticket-board");
      expect(await screen.findByTestId("project-session-panel")).toHaveTextContent(
        "Chat with lead-1",
      );
      expect(screen.queryByRole("tablist", { name: "Project tools" })).toBeNull();

      // Team covers the ticket and its chat, so Escape closes Team and leaves both open.
      openProjectMenu();
      fireEvent.click(await screen.findByRole("menuitem", { name: "Team" }));
      const coveringTeam = await screen.findByRole("tabpanel", { name: "Team" });
      const teamHeading = within(coveringTeam).getByRole("heading", { name: "Team" });
      await waitFor(() => expect(teamHeading).toHaveFocus());
      // The covered ticket and its chat stay mounted but can't take focus.
      const coveredTicket = screen.getByTestId("factory-ticket-panel").closest("aside");
      expect(coveredTicket).toHaveAttribute("inert");
      fireEvent.keyDown(teamHeading, { key: "Escape" });
      expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull();
      expect(screen.getByRole("button", { name: "Project actions for Payments" })).toHaveFocus();
      expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);
      expect(screen.getByTestId("location")).toHaveTextContent("chat=lead-1");
      expect(screen.getByTestId("project-session-panel")).toHaveTextContent("Chat with lead-1");
      expect(coveredTicket).not.toHaveAttribute("inert");

      // Closing the chat, then going back to the board, returns the board for the tools below.
      fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
      fireEvent.click(screen.getByRole("link", { name: "Back to board" }));
      await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
      expect(board.closest("[hidden]")).toBeNull();

      board.scrollLeft = 96;
      await within(board).findByRole("link", { name: /Fix the login redirect/ });
      const laneScroller = screen.getByTestId("factory-lane-open").lastElementChild!;
      fireEvent.pointerDown(laneScroller);
      laneScroller.scrollTop = 148;
      fireEvent.scroll(laneScroller);

      openProjectMenu();
      fireEvent.click(await screen.findByRole("menuitem", { name: "Files" }));
      const files = await screen.findByRole("tabpanel", { name: "Files" });
      expect(files).toHaveClass("fixed", "inset-0");
      expect(screen.getByTestId("location")).toHaveTextContent("tool=files");
      expect(screen.getByTestId("factory-ticket-board")).toBe(board);
      expect(board.closest("[hidden]")).not.toBeNull();
      // A hidden board loses its scroll position, as it does in a browser.
      laneScroller.scrollTop = 0;
      fireEvent.scroll(laneScroller);
      // A folder draft survives a failed settings refresh.
      fireEvent.pointerDown(within(files).getByRole("button", { name: "New" }), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Folder" }));
      const draft = within(files).getByRole("textbox", { name: "New folder name" });
      fireEvent.change(draft, { target: { value: "Keep during transient failure" } });
      refuseSettings = true;
      await act(async () => {
        await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
        // Let the failed refresh reach the page before checking what survived it.
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });
      expect(screen.getByRole("tabpanel", { name: "Files" })).toBe(files);
      expect(draft).toBeInTheDocument();
      expect(draft).toHaveValue("Keep during transient failure");
      refuseSettings = false;
      await act(async () => {
        await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
      });
      fireEvent.click(within(files).getByRole("button", { name: "Close files" }));
      expect(screen.queryByRole("tabpanel", { name: "Files" })).toBeNull();
      expect(board.closest("[hidden]")).toBeNull();
      expect(board.scrollLeft).toBe(96);
      expect(screen.getByTestId("factory-lane-open").lastElementChild).toBe(laneScroller);
      expect(laneScroller.scrollTop).toBe(148);
      // With no rail tab, focus returns to the project menu.
      expect(screen.getByRole("button", { name: "Project actions for Payments" })).toHaveFocus();

      openProjectMenu();
      fireEvent.click(await screen.findByRole("menuitem", { name: "Team" }));
      const team = await screen.findByRole("tabpanel", { name: "Team" });
      expect(team).toHaveClass("fixed", "inset-0");
      expect(screen.getByTestId("location")).toHaveTextContent("tool=team");
      expect(within(team).getByRole("heading", { name: "Team" })).toHaveFocus();
      // The menu opened a tool, not one of its own dialogs.
      expect(screen.queryByTestId("factory-share-dialog")).toBeNull();
      fireEvent.click(within(team).getByRole("button", { name: "Close team" }));
      expect(screen.queryByRole("tabpanel", { name: "Team" })).toBeNull();
      expect(screen.getByRole("button", { name: "Project actions for Payments" })).toHaveFocus();
    } finally {
      viewport.phone = false;
    }
  });
});

describe("Factory project automations tool", () => {
  it("offers Automations in the rail when automations are on and the server files them under projects", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, undefined, { serverInfo: { scheduled_task_projects: true } });
    const rail = await screen.findByRole("tablist", { name: "Project tools" });
    expect(
      within(rail)
        .getAllByRole("tab")
        .map((tab) => tab.getAttribute("aria-label")),
    ).toEqual(["Files", "Team", "Automations"]);
  });

  it.each([
    ["automations are off", { scheduled_task_projects: true, automations_enabled: false }],
    ["the server does not file them under projects", { scheduled_task_projects: false }],
  ])("keeps Automations out of the rail and opens no panel when %s", async (_case, serverInfo) => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, "/projects/Payments?tool=automations", { serverInfo });
    const rail = await screen.findByRole("tablist", { name: "Project tools" });
    expect(
      within(rail)
        .getAllByRole("tab")
        .map((tab) => tab.getAttribute("aria-label")),
    ).toEqual(["Files", "Team"]);
    expect(screen.queryByRole("tabpanel")).toBeNull();
  });

  it("opens the Automations panel from the rail, its heading taking focus", async () => {
    const roster = serveRoster();
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) =>
        path === "/v1/scheduled-tasks" ? [200, { scheduled_tasks: [] }] : roster(method, path),
    });
    renderHome(true, undefined, { serverInfo: { scheduled_task_projects: true } });
    fireEvent.click(await screen.findByRole("tab", { name: "Automations" }));
    const panel = await screen.findByRole("tabpanel", { name: "Automations" });
    expect(screen.getByTestId("location")).toHaveTextContent("tool=automations");
    expect(within(panel).getByRole("heading", { name: "Automations" })).toHaveFocus();
    expect(panel).not.toHaveAttribute("data-escape-owner");
    expect(
      await within(panel).findByText("No automations are filed in this project yet."),
    ).toBeInTheDocument();
  });

  it("opens Automations full-screen from a phone's project menu when the gate is on", async () => {
    viewport.phone = true;
    mockProjectFolderMenu();
    const roster = serveRoster();
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) =>
        path === "/v1/scheduled-tasks" ? [200, { scheduled_tasks: [] }] : roster(method, path),
    });
    renderHome(true, undefined, { serverInfo: { scheduled_task_projects: true } });
    await screen.findByTestId("factory-ticket-board");
    openProjectMenu();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Automations" }));
    const panel = await screen.findByRole("tabpanel", { name: "Automations" });
    expect(panel).toHaveClass("fixed", "inset-0");
    expect(screen.getByTestId("location")).toHaveTextContent("tool=automations");
  });

  it("leaves Automations out of a phone's project menu when the gate is off", async () => {
    viewport.phone = true;
    mockProjectFolderMenu();
    serve({ owned: true, level: LEVEL_EDIT, override: serveRoster() });
    renderHome(true, undefined, { serverInfo: { scheduled_task_projects: false } });
    await screen.findByTestId("factory-ticket-board");
    openProjectMenu();
    expect(await screen.findByRole("menuitem", { name: "Team" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Automations" })).toBeNull();
  });
});

describe("Factory board background refresh", () => {
  it.each([
    { resource: "settings", owned: true },
    { resource: "projects", owned: true },
    { resource: "settings", owned: false },
    { resource: "projects", owned: false },
    { resource: "shared", owned: false },
  ] as const)(
    "preserves a comment draft on a transient $resource failure (owned=$owned)",
    async ({ resource, owned }) => {
      let unavailable = false;
      const resourceQuery = {
        settings: {
          path: `/v1/projects/${PROJECT_ID}/factory`,
          key: factoryKeys.settings(PROJECT_ID),
        },
        shared: { path: "/v1/factory/shared-projects", key: ["factory-shared-project"] },
        projects: { path: "/v1/sessions/projects", key: ["projects"] },
      }[resource];
      serve({
        owned,
        level: LEVEL_EDIT,
        override: (_method, path) =>
          unavailable && path === resourceQuery.path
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
          queryKey: resourceQuery.key,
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
    const client = renderHome(true, undefined, { client: new QueryClient() });
    await openTicketCard();
    const draftsFor = await seedNewTicketDrafts();
    denied = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    await waitFor(() => expect(screen.queryByTestId("factory-ticket-board")).toBeNull());
    expect(screen.queryByRole("textbox", { name: "Comment" })).toBeNull();
    // The refusal drops this project's drafts, but no other project's.
    expect(draftsFor(PROJECT_ID)).toEqual([]);
    expect(draftsFor("other-project")).toHaveLength(1);
    if (status === 404) expect(screen.getByTestId("sessions-board")).toBeInTheDocument();
    else expect(screen.getByRole("alert")).toBeInTheDocument();
  });
});

describe("Factory board under a rate limit", () => {
  const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
  const refused = { error: { message: "Too many requests. Please wait a moment and try again." } };
  const attachment = {
    event_id: "original-output",
    position: 1,
    output: { type: "file", file_id: "original-file", title: "Original attachment" },
    file: {
      id: "original-file",
      filename: "notes.txt",
      title: "Original attachment",
      description: "",
      kind: "artifact",
      content_type: "text/plain",
      bytes: 12,
      created_at: 0,
      ticket_id: TICKET_ID,
      folder: "",
      user_id: null,
      session_id: "lead-1",
      url: `/v1/projects/${PROJECT_ID}/files/original-file/content`,
    },
  };

  it("waits out Retry-After before retrying a refused attachments read", async () => {
    let attachmentReads = 0;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) => {
        if (path !== `${ticketPath}/attachments`) return undefined;
        attachmentReads += 1;
        if (attachmentReads === 1) return [429, refused, { "Retry-After": "2" }];
        return [200, { object: "list", data: [attachment], next_cursor: null }];
      },
    });
    const client = new QueryClient({ defaultOptions: { queries: APP_QUERY_DEFAULTS } });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`, { client });
    const panel = await screen.findByTestId("factory-ticket-panel");
    // Well inside the 2 s Retry-After, the refused read has not been sent again.
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 500);
      });
    });
    expect(attachmentReads).toBe(1);
    expect(
      await within(panel).findByText("Original attachment", {}, { timeout: 8_000 }),
    ).toBeInTheDocument();
    expect(attachmentReads).toBe(2);
  }, 15_000);

  it("keeps cached unread markers while the window is open and reads them again after", async () => {
    let refuseSummary = false;
    let ticketRead = false;
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path, _body, url) => {
        if (refuseSummary && path === `/v1/projects/${PROJECT_ID}/tickets/summary`)
          return [429, refused, { "Retry-After": "2" }];
        if (
          ticketRead &&
          path === `/v1/projects/${PROJECT_ID}/read-state` &&
          url.searchParams.get("stage_id") === "open"
        )
          return [
            200,
            {
              object: "list",
              data: [{ ticket_id: TICKET_ID, last_position: 1, seen_position: 1, unread: false }],
              next_cursor: null,
            },
          ];
        return undefined;
      },
    });
    const client = renderHome(true, "/projects/Payments", { banner: true });
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    const marker = () => within(card.parentElement!).getByTestId("factory-card-comments");
    // The first load is not refused, so the markers are read and cached before the window.
    await waitFor(() => expect(marker()).toHaveAttribute("data-unread"));
    const readStateReads = () =>
      recorded.filter((request) => request.path.includes("/read-state")).length;
    const ticketListReads = () =>
      recorded.filter((request) => request.path.includes("/tickets?")).length;

    // A refused summary read opens the page's window.
    refuseSummary = true;
    await act(async () => {
      await client.invalidateQueries({ predicate: (query) => query.queryKey.includes("summary") });
    });
    await waitFor(() => expect(rateLimitRemainingMs()).toBeGreaterThan(0));
    refuseSummary = false;
    expect(marker()).toHaveAttribute("data-unread");

    // The lanes reload while the window is open: the tickets load, the cached markers stay,
    // and no read-state is sent. Meanwhile the ticket is read elsewhere.
    ticketRead = true;
    const readsBeforeRefresh = readStateReads();
    const listsBeforeRefresh = ticketListReads();
    await act(async () => {
      await client.invalidateQueries({ predicate: (query) => query.queryKey.includes("lane") });
    });
    await waitFor(() => expect(ticketListReads()).toBeGreaterThan(listsBeforeRefresh));
    expect(readStateReads()).toBe(readsBeforeRefresh);
    expect(marker()).toHaveAttribute("data-unread");
    expect(within(lane).getByRole("link", { name: /Fix the login redirect/ })).toBeInTheDocument();

    // Once the window ends, the page's cached markers are read again and the stale dot clears.
    await waitFor(() => expect(marker()).not.toHaveAttribute("data-unread"), { timeout: 5_000 });
    expect(readStateReads()).toBeGreaterThan(readsBeforeRefresh);
  }, 15_000);

  it("keeps a recovered marker when a lane reload from inside the window lands after it", async () => {
    let refuseSummary = false;
    let ticketRead = false;
    let holdTickets = false;
    let releaseTickets: () => void = () => {};
    const ticketsHeld = new Promise<void>((resolve) => {
      releaseTickets = resolve;
    });
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: async (_method, path, _body, url) => {
        if (refuseSummary && path === `/v1/projects/${PROJECT_ID}/tickets/summary`)
          return [429, refused, { "Retry-After": "2" }];
        const openStage = url.searchParams.get("stage_id") === "open";
        if (holdTickets && openStage && path === `/v1/projects/${PROJECT_ID}/tickets`)
          await ticketsHeld;
        if (ticketRead && openStage && path === `/v1/projects/${PROJECT_ID}/read-state`)
          return [
            200,
            {
              object: "list",
              data: [{ ticket_id: TICKET_ID, last_position: 1, seen_position: 1, unread: false }],
              next_cursor: null,
            },
          ];
        return undefined;
      },
    });
    const client = renderHome(true, "/projects/Payments", { banner: true });
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    const marker = () => within(card.parentElement!).getByTestId("factory-card-comments");
    await waitFor(() => expect(marker()).toHaveAttribute("data-unread"));

    refuseSummary = true;
    await act(async () => {
      await client.invalidateQueries({ predicate: (query) => query.queryKey.includes("summary") });
    });
    await waitFor(() => expect(rateLimitRemainingMs()).toBeGreaterThan(0));
    refuseSummary = false;

    // The lanes reload inside the window, but their tickets arrive only after the recovery.
    ticketRead = true;
    holdTickets = true;
    act(() => {
      void client.invalidateQueries({ predicate: (query) => query.queryKey.includes("lane") });
    });
    await waitFor(() => expect(marker()).not.toHaveAttribute("data-unread"), { timeout: 5_000 });

    // The reload's markers were cached before the recovery; the recovered ones win.
    act(() => releaseTickets());
    const settledCard = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    await waitFor(() =>
      expect(client.isFetching({ predicate: (query) => query.queryKey.includes("lane") })).toBe(0),
    );
    expect(
      within(settledCard.parentElement!).getByTestId("factory-card-comments"),
    ).not.toHaveAttribute("data-unread");
  }, 15_000);

  it("reads a page's markers again once the rate-limit window ends", async () => {
    // Another panel's refused request opens a one-second window before this board loads,
    // so the first page has no cached markers to show.
    await observeServerResponse(() =>
      Promise.resolve(
        new Response("{}", {
          status: 429,
          headers: { "content-type": "application/json", "Retry-After": "1" },
        }),
      ),
    );
    // The page's tickets arrive only after its markers have been recovered.
    let releaseTickets: () => void = () => {};
    const ticketsHeld = new Promise<void>((resolve) => {
      releaseTickets = resolve;
    });
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: async (_method, path, _body, url) => {
        if (
          path === `/v1/projects/${PROJECT_ID}/tickets` &&
          url.searchParams.get("stage_id") === "open"
        )
          await ticketsHeld;
        return undefined;
      },
    });
    const client = renderHome(true, "/projects/Payments", { banner: true });
    const openStageReads = () =>
      recorded.filter(
        (request) => request.path.includes("/read-state") && request.path.includes("stage_id=open"),
      ).length;
    expect(openStageReads()).toBe(0);
    // When the window ends, the recovery reads the page once and stores its markers.
    const storedMarkers = () =>
      client.getQueryData([...factoryKeys.boardReadState(PROJECT_ID, identity.owner), "open"]);
    await waitFor(() => expect(storedMarkers()).toBeDefined(), { timeout: 5_000 });
    expect(openStageReads()).toBe(1);

    // The tickets arrive after the recovery: their card still shows the unread marker.
    releaseTickets();
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    expect(within(card.parentElement!).getByTestId("factory-card-comments")).toHaveAttribute(
      "data-unread",
    );
    expect(openStageReads()).toBe(1);
  });

  it("keeps a newer marker read when an older recovery read lands after it", async () => {
    // Another panel's refused request opens a one-second window before this board loads.
    await observeServerResponse(() =>
      Promise.resolve(
        new Response("{}", {
          status: 429,
          headers: { "content-type": "application/json", "Retry-After": "1" },
        }),
      ),
    );
    // The recovery's read (the first one sent) is held and answers with the ticket already read.
    let releaseRecovery: () => void = () => {};
    const recoveryHeld = new Promise<void>((resolve) => {
      releaseRecovery = resolve;
    });
    let recoveryParsed = false;
    let markerReads = 0;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: async (_method, path, _body, url) => {
        if (
          path !== `/v1/projects/${PROJECT_ID}/read-state` ||
          url.searchParams.get("stage_id") !== "open"
        )
          return undefined;
        markerReads += 1;
        if (markerReads > 1) return undefined;
        await recoveryHeld;
        // Flags once the client has parsed the recovery's answer, so its outcome is settled.
        const answer = new Response(
          JSON.stringify({
            object: "list",
            data: [{ ticket_id: TICKET_ID, last_position: 1, seen_position: 1, unread: false }],
            next_cursor: null,
          }),
          { headers: { "Content-Type": "application/json" } },
        );
        const parse = answer.json.bind(answer);
        answer.json = async () => {
          const value = await parse();
          recoveryParsed = true;
          return value;
        };
        return [200, answer];
      },
    });
    const client = renderHome(true, "/projects/Payments", { banner: true });
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    const marker = () => within(card.parentElement!).getByTestId("factory-card-comments");
    await waitFor(() => expect(markerReads).toBe(1), { timeout: 5_000 });

    // A board refresh reads the page while the recovery is held, and its newer answer is unread.
    await act(async () => {
      await client.invalidateQueries({ predicate: (query) => query.queryKey.includes("lane") });
    });
    await waitFor(() => expect(markerReads).toBe(2));
    await waitFor(() => expect(marker()).toHaveAttribute("data-unread"));

    // The older recovery answer lands last and must not clear the newer unread marker.
    releaseRecovery();
    await waitFor(() => expect(recoveryParsed).toBe(true));
    expect(marker()).toHaveAttribute("data-unread");
    expect(markerReads).toBe(2);
  }, 15_000);

  it("keeps a recovery read's markers when the newer read of the page fails", async () => {
    await observeServerResponse(() =>
      Promise.resolve(
        new Response("{}", {
          status: 429,
          headers: { "content-type": "application/json", "Retry-After": "1" },
        }),
      ),
    );
    // The recovery's read is held; the board refresh's read fails while it waits.
    let releaseRecovery: () => void = () => {};
    const recoveryHeld = new Promise<void>((resolve) => {
      releaseRecovery = resolve;
    });
    let markerReads = 0;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: async (_method, path, _body, url) => {
        if (
          path !== `/v1/projects/${PROJECT_ID}/read-state` ||
          url.searchParams.get("stage_id") !== "open"
        )
          return undefined;
        markerReads += 1;
        if (markerReads > 1) return [500, { error: { message: "unavailable" } }];
        await recoveryHeld;
        return undefined;
      },
    });
    const client = renderHome(true, "/projects/Payments", { banner: true });
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    const marker = () => within(card.parentElement!).getByTestId("factory-card-comments");
    await waitFor(() => expect(markerReads).toBe(1), { timeout: 5_000 });

    await act(async () => {
      await client.invalidateQueries({ predicate: (query) => query.queryKey.includes("lane") });
    });
    await waitFor(() => expect(markerReads).toBe(2));

    // With the newer read failed, the recovery's answer is the page's only markers.
    releaseRecovery();
    await waitFor(() => expect(marker()).toHaveAttribute("data-unread"));
    expect(markerReads).toBe(2);
  }, 15_000);

  it("keeps a recovery read's markers when the newer read's tickets fail after its markers", async () => {
    await observeServerResponse(() =>
      Promise.resolve(
        new Response("{}", {
          status: 429,
          headers: { "content-type": "application/json", "Retry-After": "1" },
        }),
      ),
    );
    // The recovery's read is held. The board refresh's markers arrive read, but its tickets
    // fail on every try, so nothing it read reaches the page.
    let releaseRecovery: () => void = () => {};
    const recoveryHeld = new Promise<void>((resolve) => {
      releaseRecovery = resolve;
    });
    let ticketsDown = false;
    let ticketTries = 0;
    let markerReads = 0;
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: async (_method, path, _body, url) => {
        const openStage = url.searchParams.get("stage_id") === "open";
        if (ticketsDown && openStage && path === `/v1/projects/${PROJECT_ID}/tickets`) {
          ticketTries += 1;
          return [500, { error: { message: "unavailable" } }];
        }
        if (path !== `/v1/projects/${PROJECT_ID}/read-state` || !openStage) return undefined;
        markerReads += 1;
        if (markerReads === 1) {
          await recoveryHeld;
          return undefined;
        }
        return [
          200,
          {
            object: "list",
            data: [{ ticket_id: TICKET_ID, last_position: 1, seen_position: 1, unread: false }],
            next_cursor: null,
          },
        ];
      },
    });
    // Three retries, so a failing ticket list is tried four times before the lane gives up.
    const client = new QueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } });
    renderHome(true, "/projects/Payments", { client, banner: true });
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    const marker = () => within(card.parentElement!).getByTestId("factory-card-comments");
    await waitFor(() => expect(markerReads).toBe(1), { timeout: 5_000 });

    ticketsDown = true;
    await act(async () => {
      await client.invalidateQueries({ predicate: (query) => query.queryKey.includes("lane") });
    });
    await waitFor(() => expect(markerReads).toBe(5));
    expect(ticketTries).toBe(4);
    await waitFor(() =>
      expect(
        client.getQueryCache().findAll({
          predicate: (query) =>
            query.queryKey.includes("lane") &&
            query.queryKey.at(-1) === "open" &&
            query.state.status === "error",
        }),
      ).toHaveLength(1),
    );

    // Only the recovery's answer can reach the page now, and it is unread.
    releaseRecovery();
    await waitFor(() => expect(marker()).toHaveAttribute("data-unread"));
  }, 15_000);

  it("reads a page's markers again after its own refused marker read", async () => {
    let markerReads = 0;
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path, _body, url) => {
        if (
          path !== `/v1/projects/${PROJECT_ID}/read-state` ||
          url.searchParams.get("stage_id") !== "open"
        )
          return undefined;
        markerReads += 1;
        return markerReads === 1 ? [429, refused, { "Retry-After": "1" }] : undefined;
      },
    });
    renderHome(true, "/projects/Payments", { banner: true });
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    const marker = () => within(card.parentElement!).getByTestId("factory-card-comments");
    await waitFor(() => expect(marker()).toHaveAttribute("data-unread"), { timeout: 5_000 });
    // Exactly two reads: the refused one, then the recovery's.
    expect(
      recorded.filter(
        (request) => request.path.includes("/read-state") && request.path.includes("stage_id=open"),
      ),
    ).toHaveLength(2);
  });

  it.each([
    ["a cached page", false],
    ["a cold page", true],
  ])(
    "keeps %s read when the ticket is marked seen while its recovered markers load",
    async (_page, cold) => {
      // A cold page waits on a window opened before the board loads; a cached page reads its
      // markers first, and its reload's refused read opens the window.
      if (cold) {
        await observeServerResponse(() =>
          Promise.resolve(
            new Response("{}", {
              status: 429,
              headers: { "content-type": "application/json", "Retry-After": "1" },
            }),
          ),
        );
      }
      let releaseSeen: () => void = () => {};
      const seenHeld = new Promise<void>((resolve) => {
        releaseSeen = resolve;
      });
      let releaseRecovery: () => void = () => {};
      const recoveryHeld = new Promise<void>((resolve) => {
        releaseRecovery = resolve;
      });
      let markerReads = 0;
      const recovery = cold ? 1 : 3;
      const recorded = serve({
        owned: true,
        level: LEVEL_EDIT,
        override: async (method, path, _body, url) => {
          if (method === "POST" && path === `${ticketPath}/seen`) {
            await seenHeld;
            return undefined;
          }
          if (
            path !== `/v1/projects/${PROJECT_ID}/read-state` ||
            url.searchParams.get("stage_id") !== "open"
          )
            return undefined;
          markerReads += 1;
          if (!cold && markerReads === 2) return [429, refused, { "Retry-After": "1" }];
          // The recovery's answer was read before the ticket was marked seen: still unread.
          if (markerReads === recovery) await recoveryHeld;
          return undefined;
        },
      });
      const client = renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`, { banner: true });
      const lane = await screen.findByRole("region", { name: "Open" });
      const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
      const marker = () => within(card.parentElement!).getByTestId("factory-card-comments");
      await waitFor(() =>
        expect(recorded.some((request) => request.path.endsWith("/seen"))).toBe(true),
      );
      if (!cold) {
        await waitFor(() => expect(marker()).toHaveAttribute("data-unread"));
        await act(async () => {
          await client.invalidateQueries({ predicate: (query) => query.queryKey.includes("lane") });
        });
      }
      await waitFor(() => expect(markerReads).toBe(recovery), { timeout: 5_000 });

      // The server acknowledges the ticket as read while the recovery's read is in flight.
      releaseSeen();
      await waitFor(() => expect(marker()).not.toHaveAttribute("data-unread"));
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 50);
        });
      });

      // The earlier answer lands after the acknowledgement and must not restore the dot.
      const markerUpdates = () =>
        client.getQueryState([...factoryKeys.boardReadState(PROJECT_ID, identity.owner), "open"])
          ?.dataUpdateCount ?? 0;
      const beforeRecovery = markerUpdates();
      releaseRecovery();
      await waitFor(() => expect(markerUpdates()).toBeGreaterThan(beforeRecovery));
      expect(marker()).not.toHaveAttribute("data-unread");
      expect(markerReads).toBe(recovery);
    },
    15_000,
  );
});

describe("Factory board groups", () => {
  const PROJECT = `/v1/projects/${PROJECT_ID}`;
  const STAGE_IDS = ["open", "done"];
  const hexId = (seed: number) => seed.toString(16).padStart(32, "a");

  // Opaque cursors bound to one cell or one grouping, with characters a query must escape.
  const cellCursor = (group: string, cell: string, page: number | "") =>
    `cell/${group}/${cell}#${page}`;
  const laneCursor = (group: string, page: number | "") => `lanes/${group}#${page}`;
  const pageOf = (cursor: string, prefix: string) =>
    cursor.startsWith(prefix) ? Number(cursor.slice(prefix.length)) : Number.NaN;
  const cellPath = (stage: string, filter: string, value: string, after?: string) =>
    `${PROJECT}/tickets?${new URLSearchParams({
      stage_id: stage,
      [filter]: value,
      ...(after === undefined ? {} : { after }),
      limit: "10",
    })}`;
  const countsPath = (values: string[]) =>
    `${PROJECT}/tickets/counts?${new URLSearchParams([["group", "owner"], ...values.map((value) => ["value", value])])}`;

  /**
   * A server with ticket filters (unless *filters* says otherwise) that compares *groups*
   * exactly: *lanePages* is each lanes page, and `cells["<value>|<stage>"]` each page of a
   * cell. `capped` cells count as 100+.
   */
  function serveGroups({
    lanePages,
    cells = {},
    capped = [],
    filters = () => true,
    groups = () => ["owner"],
    stages,
    level = LEVEL_READ,
    override,
  }: {
    lanePages: TicketGroupLane[][];
    cells?: Record<string, ReturnType<typeof ticket>[][]>;
    capped?: string[];
    /** `null` leaves ticket_filters out, and `undefined` groups the list, as older servers do. */
    filters?: () => boolean | null;
    groups?: () => string[] | undefined;
    /** Stages in place of the default Open and Done. */
    stages?: { id: string; name: string; is_complete: boolean; outcome?: string | null }[];
    level?: number;
    override?: (
      method: string,
      path: string,
      url: URL,
    ) => Reply | undefined | Promise<Reply | undefined>;
  }): Recorded[] {
    return serve({
      owned: true,
      level,
      extraSettings: () => ({
        ticket_filters: filters() ?? undefined,
        ticket_filter_groups: groups(),
        ...(stages && { stages: { stages } }),
      }),
      override: async (method, path, _body, url) => {
        const fromTest = await override?.(method, path, url);
        if (fromTest) return fromTest;
        const group = url.searchParams.get("group");
        const after = url.searchParams.get("after");
        if (path === `${PROJECT}/tickets/lanes`) {
          const index = after === null ? 0 : pageOf(after, laneCursor(`${group}`, ""));
          if (Number.isNaN(index)) return [400, { error: { message: "Wrong lanes cursor" } }];
          const more = index + 1 < lanePages.length;
          const next_cursor = more ? laneCursor(`${group}`, index + 1) : null;
          return [200, { group, lanes: lanePages[index], has_more: more, next_cursor }];
        }
        if (path === `${PROJECT}/tickets/counts`) {
          const count = (value: string, id: string) =>
            capped.includes(`${value}|${id}`)
              ? { id, count: 100, more: true }
              : { id, count: (cells[`${value}|${id}`] ?? []).flat().length, more: false };
          const values = url.searchParams.getAll("value");
          const lanes = values.map((value) => ({
            value,
            stages: (stages?.map((stage) => stage.id) ?? STAGE_IDS).map((id) => count(value, id)),
          }));
          return [200, { group, lanes }];
        }
        if (path !== `${PROJECT}/tickets` || !url.searchParams.has("owner")) return undefined;
        const cell = `${url.searchParams.get("owner")}|${url.searchParams.get("stage_id")}`;
        const pages = cells[cell] ?? [[]];
        // Like the server, a cursor from another cell is refused.
        const index = after === null ? 0 : pageOf(after, cellCursor("owner", cell, ""));
        if (Number.isNaN(index)) return [400, { error: { message: "Wrong cell cursor" } }];
        const next_cursor = index + 1 < pages.length ? cellCursor("owner", cell, index + 1) : null;
        return [200, { object: "list", data: pages[index], next_cursor }];
      },
    });
  }

  async function chooseGroup(current: string, option: string) {
    fireEvent.keyDown(await screen.findByRole("button", { name: current }), { key: "ArrowDown" });
    fireEvent.click(await screen.findByRole("menuitemradio", { name: option }));
  }

  /** Checks or unchecks one filter in the board's filter menu, then closes the menu. */
  async function toggleFilter(category: string, option: string) {
    fireEvent.keyDown(await screen.findByRole("button", { name: /^Filter tickets/ }), {
      key: "ArrowDown",
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: new RegExp(`^${category}`) }));
    fireEvent.click(await screen.findByRole("menuitemcheckbox", { name: option }));
    fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  }

  async function laneCell(lane: string, stage = "Open") {
    const section = await screen.findByRole("region", { name: `${lane} lane` });
    return within(section).findByRole("group", { name: stage });
  }

  function laneLabels() {
    return screen
      .getAllByTestId("factory-group-lane")
      .map((lane) => lane.getAttribute("aria-label"));
  }

  // The filters live in a menu, so it has to work without a mouse and close every way it can.
  it("filters from the keyboard, gives focus back on Escape, and closes on a right press", async () => {
    const recorded = serve({ owned: true, level: LEVEL_READ });
    const user = userEvent.setup();
    render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <TooltipProvider>
          <MemoryRouter>
            <FactoryTicketBoard
              projectId={PROJECT_ID}
              projectName="Payments"
              viewerId="owner@example.com"
              actionFiltersSupported
              stages={[{ id: "open", name: "Open" }]}
              initialStageId="open"
              canEdit={false}
              groupings={["owner"]}
              groupingsReported
              betaViews={null}
              viewNavigation={null}
              rulesOpen={false}
              rulesView={null}
              searchQuery=""
              selectedTicketId={null}
              scrollPaused={false}
            />
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
    screen.getByRole("button", { name: "Filter tickets" }).focus();
    await user.keyboard("{Enter}");
    await waitFor(() => expect(screen.getByRole("searchbox", { name: "Filter by" })).toHaveFocus());
    // Down past Owner to Ticket action, whose submenu opens on its first value.
    await user.keyboard("{ArrowDown}{ArrowDown}{ArrowRight}");
    await waitFor(() =>
      expect(screen.getByRole("menuitemcheckbox", { name: "Needs you" })).toHaveFocus(),
    );
    await user.keyboard("{ArrowDown} ");
    expect(screen.getByRole("menuitemcheckbox", { name: "Needs input" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    await waitFor(() =>
      expect(recorded.some(({ path }) => path.includes("needs=input"))).toBe(true),
    );
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(screen.getByRole("button", { name: "Filter tickets, 1 applied" })).toHaveFocus();
    // A right or middle press outside closes it at pointerdown, before any click.
    await user.keyboard("{Enter}");
    await screen.findByRole("menu");
    fireEvent.pointerDown(document.body, { button: 2 });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  });

  // Guards viewer changes and returning filters: cached pages and totals must restart together.
  it("isolates viewer pages and exact capped unknown totals", async () => {
    let viewer = "first@example.com";
    let visits = 0;
    let projectId = PROJECT_ID;
    const recorded = serve({
      owned: true,
      level: LEVEL_READ,
      override: (_method, path, _body, url) => {
        const after = url.searchParams.get("after");
        if (path.endsWith("/tickets/summary"))
          return [
            200,
            {
              stages: [
                {
                  id: "open",
                  count: viewer === "second@example.com" ? null : visits ? 100 : 1,
                  more: viewer !== "second@example.com" && visits > 0,
                  complete: viewer !== "second@example.com" && visits === 0,
                },
                { id: "done", count: 0, more: false },
              ],
            },
          ];
        if (path.endsWith("/tickets"))
          return [
            200,
            {
              data:
                url.searchParams.get("stage_id") === "open"
                  ? [ticket({ title: `${viewer} ${after ? "later" : "first"}` })]
                  : [],
              next_cursor: !after && url.searchParams.get("stage_id") === "open" ? "more" : null,
            },
          ];
        return undefined;
      },
    });
    const approachEnd = observeLanePages();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const subject = () => (
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <MemoryRouter>
            <FactoryTicketBoard
              projectId={projectId}
              projectName="Payments"
              viewerId={viewer}
              actionFiltersSupported
              stages={[
                { id: "open", name: "Open" },
                { id: "done", name: "Done", is_complete: true },
              ]}
              initialStageId="open"
              canEdit={false}
              groupings={["owner"]}
              groupingsReported
              betaViews={null}
              viewNavigation={null}
              rulesOpen={false}
              rulesView={null}
              searchQuery=""
              selectedTicketId={null}
              scrollPaused={false}
            />
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>
    );
    const rendered = render(subject());
    await toggleFilter("Ticket action", "Needs you");
    await screen.findByRole("link", { name: /first@example.com first/ });
    await approachEnd(screen.getByTestId("factory-lane-open").lastElementChild as HTMLElement);
    await screen.findByRole("link", { name: /first@example.com later/ });
    viewer = "second@example.com";
    rendered.rerender(subject());
    expect(screen.queryByRole("link", { name: /first@example.com/ })).toBeNull();
    await screen.findByRole("link", { name: /second@example.com first/ });
    expect(await screen.findByText("Count unavailable")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /second@example.com later/ })).toBeNull();
    viewer = "first@example.com";
    visits += 1;
    rendered.rerender(subject());
    await screen.findByText("100+");
    await screen.findByRole("link", { name: /first@example.com first/ });
    expect(screen.queryByRole("link", { name: /first@example.com later/ })).toBeNull();
    await toggleFilter("Owner", "Yours");
    expect(screen.getByRole("button", { name: "Filter tickets, 1 applied" })).toBeInTheDocument();
    const beforeViewer = recorded.length;
    viewer = "second@example.com";
    rendered.rerender(subject());
    await screen.findByRole("link", { name: /second@example.com first/ });
    expect(screen.getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
    expect(recorded.slice(beforeViewer).some(({ path }) => /[?&]owner=/.test(path))).toBe(false);
    await toggleFilter("Owner", "Yours");
    const beforeProject = recorded.length;
    projectId = "11111111111111111111111111111111";
    rendered.rerender(subject());
    await screen.findByRole("link", { name: /second@example.com first/ });
    expect(screen.getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
    expect(recorded.slice(beforeProject).some(({ path }) => /[?&]owner=/.test(path))).toBe(false);
  });

  it("shows a lane's kept first page and count at once when the board comes back", async () => {
    let visit = 0;
    const recorded = serve({
      owned: true,
      level: LEVEL_READ,
      override: (_method, path, _body, url) => {
        const after = url.searchParams.get("after");
        const open = url.searchParams.get("stage_id") === "open";
        if (path.endsWith("/tickets/summary"))
          return [
            200,
            {
              stages: [
                { id: "open", count: 2 + visit },
                { id: "done", count: 0 },
              ],
            },
          ];
        if (!path.endsWith("/tickets")) return undefined;
        const title = `${after ? "Later" : "First"} ${visit}`;
        const data = open ? [ticket({ id: after ? NEW_TICKET_ID : TICKET_ID, title })] : [];
        return [200, { data, next_cursor: open && !after ? "more" : null }];
      },
    });
    const approachEnd = observeLanePages();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const board = (
      <QueryClientProvider client={client}>
        <TooltipProvider>
          <MemoryRouter>
            <FactoryTicketBoard
              projectId={PROJECT_ID}
              projectName="Payments"
              viewerId="owner@example.com"
              stages={[
                { id: "open", name: "Open" },
                { id: "done", name: "Done", is_complete: true },
              ]}
              initialStageId="open"
              canEdit={false}
              groupings={[]}
              groupingsReported
              betaViews={null}
              viewNavigation={null}
              rulesOpen={false}
              rulesView={null}
              searchQuery=""
              selectedTicketId={null}
              scrollPaused={false}
            />
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>
    );
    const rendered = render(board);
    await screen.findByRole("link", { name: /First 0/ });
    await approachEnd(screen.getByTestId("factory-lane-open").lastElementChild as HTMLElement);
    await screen.findByRole("link", { name: /Later 0/ });
    rendered.rerender(<p>Elsewhere</p>);
    // Long enough for a query nothing watches and nothing keeps to be dropped.
    await act(async () => {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 20);
      });
    });
    visit = 1;
    const returned = recorded.length;
    rendered.rerender(board);
    const lane = screen.getByTestId("factory-lane-open");
    expect(within(lane).getByRole("link", { name: /First 0/ })).toBeInTheDocument();
    expect(within(lane).getByText("2")).toBeInTheDocument();
    expect(within(lane).getByRole("status", { name: "Refreshing Open" })).toBeInTheDocument();
    await within(lane).findByRole("link", { name: /First 1/ });
    await within(lane).findByText("3");
    expect(within(lane).queryByRole("status", { name: "Refreshing Open" })).toBeNull();
    // Only the first page was kept and read again; later ones wait for a scroll.
    expect(within(lane).queryByRole("link", { name: /Later/ })).toBeNull();
    expect(recorded.slice(returned).some(({ path }) => path.includes("after="))).toBe(false);
  });

  // Guards filtering across HTTP paging, count proof and real comment invalidation.
  const otherOwner = "pat@example.test";

  function serveActionFilters() {
    identity.owner = "owner@example.com";
    let cleared = false;
    const row = ticket({ title: "Needle decision" });
    const next = ticket({ id: NEW_TICKET_ID, title: "Needle later decision" });
    return serve({
      owned: true,
      level: LEVEL_MANAGE,
      extraSettings: () => ({
        ticket_filters: true,
        ticket_owner_handoffs: true,
        ticket_filter_groups: ["owner"],
        ticket_action_filters: { needs: ["you", "input"], unknown_counts: true },
      }),
      override: (method, path, _body, url) => {
        if (path === "/v1/me") return [200, { user_id: "owner@example.com" }];
        if (path.endsWith("/tickets/owner-candidates"))
          return [200, { data: [{ user_id: otherOwner }], next_cursor: null }];
        const needs = url.searchParams.get("needs");
        const yours = url.searchParams.get("owner") === otherOwner;
        const after = url.searchParams.get("after");
        const count = {
          count: cleared ? 0 : yours ? null : 1,
          more: false,
          complete: !yours || cleared,
        };
        const stages = [
          { id: "open", ...count },
          { id: "done", count: 0, more: false, complete: true },
        ];
        if (path.endsWith("/tickets/summary"))
          return [
            200,
            {
              stages:
                url.searchParams.has("q") && !cleared
                  ? [{ id: "open", count: 100, more: true, complete: false }]
                  : stages,
            },
          ];
        if (path.endsWith("/tickets/lanes"))
          return [200, { group: "owner", lanes: [{ value: otherOwner }], next_cursor: null }];
        if (path.endsWith("/tickets/counts"))
          return [200, { group: "owner", lanes: [{ value: otherOwner, stages }] }];
        if (path.endsWith("/tickets/search"))
          return [
            200,
            {
              data:
                cleared || !after
                  ? []
                  : [
                      {
                        ...(after === "scan" ? row : next),
                        match: { field: "title", snippet: "" },
                      },
                    ],
              next_cursor: cleared ? null : !after ? "scan" : after === "scan" ? "last" : null,
            },
          ];
        if (path.endsWith("/tickets") && method === "GET")
          return [
            200,
            {
              data:
                needs && !cleared && (yours || after) && url.searchParams.get("stage_id") === "open"
                  ? [row]
                  : [],
              next_cursor:
                needs && !yours && !after && !cleared && url.searchParams.get("stage_id") === "open"
                  ? "scan"
                  : null,
            },
          ];
        if (path.endsWith("/comments") && method === "POST") {
          cleared = true;
          return [200, { ticket: row, comment: { ...events[1], position: 2 } }];
        }
        if (path === `${PROJECT}/tickets/${TICKET_ID}`) return [200, row];
        return undefined;
      },
    });
  }

  it("keeps action filters and truthful totals through paging and owner grouping", async () => {
    const recorded = serveActionFilters();
    const approachEnd = observeLanePages();
    renderHome(true);
    await toggleFilter("Ticket action", "Needs you");
    let open = await screen.findByRole("region", { name: "Open" });
    await approachEnd(open.lastElementChild as HTMLElement);
    expect(await within(open).findByRole("link", { name: /Needle decision/ })).toBeInTheDocument();
    expect(within(open).getByRole("heading")).toHaveTextContent("1");
    await toggleFilter("Owner", `Pat ${otherOwner}`);
    open = await screen.findByRole("region", { name: "Open" });
    expect(await within(open).findByText("Count unavailable")).toBeInTheDocument();
    await chooseGroup("Group tickets into lanes", "Owner");
    const cell = await laneCell(otherOwner);
    expect(await within(cell).findByRole("link", { name: /Needle decision/ })).toBeInTheDocument();
    expect(within(cell).getByText("Count unavailable")).toBeInTheDocument();
    expect(
      recorded.some(({ path }) => path.includes("needs=you") && path.includes("after=scan")),
    ).toBe(true);
    expect(
      recorded.some(
        ({ path }) => path.includes("/tickets/counts") && path.includes("owner=pat%40example.test"),
      ),
    ).toBe(true);
  });

  it("keeps action filters through search, comments and switching actions", async () => {
    const recorded = serveActionFilters();
    renderHome(true, "/projects/Payments?needs=you");
    await toggleFilter("Owner", `Pat ${otherOwner}`);
    await chooseGroup("Group tickets into lanes", "Owner");
    await laneCell(otherOwner);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    act(() => useProjectBoardSearchStore.getState().setQuery("needle"));
    advanceTicketSearch();
    const results = await screen.findByRole("region", { name: "Ticket search results" });
    expect(await within(results).findByText("100+ matching tickets")).toBeInTheDocument();
    fireEvent.click(await within(results).findByRole("button", { name: "Search more tickets" }));
    expect(
      await within(results).findByRole("link", { name: /Needle decision/ }),
    ).toBeInTheDocument();
    fireEvent.click(await within(results).findByRole("button", { name: "Search more tickets" }));
    expect(
      await within(results).findByRole("link", { name: /Needle later decision/ }),
    ).toBeInTheDocument();
    fireEvent.click(within(results).getByRole("link", { name: /Needle decision/ }));
    const panel = await screen.findByTestId("factory-ticket-panel");
    fireEvent.change(await within(panel).findByRole("textbox", { name: "Comment" }), {
      target: { value: "Answer the open question" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Comment" }));
    expect(await within(results).findByText("0 matching tickets")).toBeInTheDocument();
    await waitFor(() =>
      expect(within(results).queryByRole("link", { name: /Needle decision/ })).toBeNull(),
    );
    act(() => useProjectBoardSearchStore.getState().setQuery(""));
    await toggleFilter("Ticket action", "Needs input");
    // Needs input replaced Needs you, and the exact owner stayed on.
    expect(screen.getByRole("button", { name: "Filter tickets, 2 applied" })).toBeInTheDocument();
    for (const route of [
      "/tickets?",
      "/tickets/summary?",
      "/tickets/counts?",
      "/tickets/search?",
    ]) {
      expect(
        recorded.some(
          ({ path }) => path.includes(route) && path.includes("owner=pat%40example.test"),
        ),
        route,
      ).toBe(true);
    }
  });

  async function renderOwnerCandidates(paginate = false) {
    identity.owner = "owner@example.com";
    const firstOwner = "sam@example.test";
    const secondOwner = "sam@example.org";
    const rows = [
      { ...ticket({ title: "First owner's ticket" }), owner_id: firstOwner },
      {
        ...ticket({ id: NEW_TICKET_ID, title: "Second owner's ticket" }),
        owner_id: secondOwner,
      },
    ];
    let release!: (reply: Reply) => void;
    const held = new Promise<Reply>((resolve) => {
      release = resolve;
    });
    const state = {
      fail: true,
      groups: ["owner"],
      ownerHandoffs: true,
      permission: LEVEL_MANAGE,
      ownerEcho: "valid" as "valid" | "missing" | "different",
      /** Holds board reads for two or more owners until released. */
      hold: null as Promise<void> | null,
    };
    const recorded = serve({
      owned: true,
      level: LEVEL_MANAGE,
      extraSettings: () => ({
        ticket_filters: true,
        ticket_owner_handoffs: state.ownerHandoffs,
        permission_level: state.permission,
        ticket_filter_groups: state.groups,
        ticket_action_filters: { needs: ["you", "input"], unknown_counts: true },
      }),
      override: async (_method, path, _body, url) => {
        const owners = url.searchParams.getAll("owner");
        if (state.hold && owners.length > 1 && /\/tickets(\/summary)?$/.test(path))
          await state.hold;
        const applied = state.ownerEcho === "valid" ? owners : owners.slice(-1);
        const filtered = rows.filter((row) => !applied.length || applied.includes(row.owner_id));
        const echo =
          owners.length > 1 && state.ownerEcho !== "missing"
            ? { applied_owners: state.ownerEcho === "valid" ? owners : ["other@example.test"] }
            : {};
        if (path.endsWith("/tickets/summary"))
          return [
            200,
            {
              ...echo,
              stages: [{ id: "open", name: "Open", count: filtered.length, more: false }],
            },
          ];
        if (path.endsWith("/tickets"))
          return [
            200,
            {
              ...echo,
              data: url.searchParams.get("stage_id") === "open" ? filtered : [],
              next_cursor: null,
            },
          ];
        if (!path.endsWith("/tickets/owner-candidates")) return undefined;
        if (!url.searchParams.has("after"))
          return paginate
            ? held
            : [
                200,
                { data: [{ user_id: firstOwner }, { user_id: secondOwner }], next_cursor: null },
              ];
        return state.fail
          ? [503, { error: { message: "People unavailable" } }]
          : [200, { data: [{ user_id: firstOwner }, { user_id: secondOwner }], next_cursor: null }];
      },
    });
    const client = renderHome(true);
    const controls = within(await screen.findByRole("region", { name: "Board controls" }));
    const board = () => within(screen.getByRole("region", { name: "Payments ticket board" }));
    const menu = () => within(screen.getAllByRole("menu").at(-1)!);
    const toggleOwner = async (option: string) => {
      fireEvent.keyDown(await controls.findByRole("button", { name: /^Filter tickets/ }), {
        key: "ArrowDown",
      });
      fireEvent.click(await menu().findByRole("menuitem", { name: /^Owner/ }));
      fireEvent.click(await menu().findByRole("menuitemcheckbox", { name: option }));
      fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    };
    const candidates = () => recorded.filter(({ path }) => path.includes("/owner-candidates"));
    const refreshOwners = (since: number) =>
      recorded
        .slice(since)
        .filter(({ path }) => /\/tickets(?:\?|\/summary)/.test(path))
        .map(({ path }) => new URL(path, "http://localhost").searchParams.getAll("owner"));
    return {
      state,
      firstOwner,
      secondOwner,
      client,
      controls,
      board,
      menu,
      toggleOwner,
      candidates,
      recorded,
      refreshOwners,
      release,
    };
  }

  it("loads owner candidates on demand, retries pages and combines exact owners", async () => {
    const {
      state,
      firstOwner,
      secondOwner,
      client,
      controls,
      board,
      menu,
      candidates,
      recorded,
      refreshOwners,
      release,
    } = await renderOwnerCandidates(true);
    await board().findByRole("link", { name: /First owner's ticket/ });
    expect(candidates()).toHaveLength(0);
    fireEvent.keyDown(controls.getByRole("button", { name: "Filter tickets" }), {
      key: "ArrowDown",
    });
    fireEvent.click(await menu().findByRole("menuitem", { name: "Owner" }));
    expect(await menu().findByText("Loading owners…")).toHaveAttribute("role", "status");
    await act(async () =>
      release([200, { data: [{ user_id: firstOwner }], next_cursor: "next/+" }]),
    );
    const firstOption = await menu().findByRole("menuitemcheckbox", { name: `Sam ${firstOwner}` });
    expect(within(firstOption).getByText("Sam")).toBeInTheDocument();
    expect(within(firstOption).queryByText(firstOwner)).toBeNull();
    fireEvent.click(await menu().findByRole("menuitem", { name: "More owners" }));
    expect(await menu().findByRole("alert")).toHaveTextContent("People unavailable");
    expect(menu().getAllByRole("menuitemcheckbox", { name: `Sam ${firstOwner}` })).toHaveLength(1);
    state.fail = false;
    fireEvent.click(menu().getByRole("menuitem", { name: "Retry owners" }));
    const secondOption = await menu().findByRole("menuitemcheckbox", {
      name: `Sam ${secondOwner}`,
    });
    const ownerOrder = () =>
      menu()
        .getAllByRole("menuitemcheckbox")
        .map((option) => option.getAttribute("aria-label"));
    const order = ownerOrder();
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["factory", PROJECT_ID] });
    });
    expect(candidates()).toHaveLength(3);
    fireEvent.click(secondOption);
    expect(ownerOrder()).toEqual(order);
    expect(menu().getByRole("menuitemcheckbox", { name: `Sam ${firstOwner}` })).toHaveAttribute(
      "aria-checked",
      "false",
    );
    fireEvent.click(menu().getByRole("menuitemcheckbox", { name: "Yours" }));
    expect(menu().getByRole("menuitemcheckbox", { name: `Sam ${secondOwner}` })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    fireEvent.click(menu().getByRole("menuitemcheckbox", { name: `Sam ${firstOwner}` }));
    fireEvent.click(menu().getByRole("menuitemcheckbox", { name: "Yours" }));
    fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(controls.getByRole("button", { name: "Filter tickets, 2 applied" })).toBeInTheDocument();
    await board().findByRole("link", { name: /First owner's ticket/ });
    await board().findByRole("link", { name: /Second owner's ticket/ });
    expect(board().getByRole("heading", { name: "Open2" })).toBeInTheDocument();
    const filteredRefresh = recorded.length;
    await act(async () => {
      await client.refetchQueries({ queryKey: factoryKeys.board(PROJECT_ID), type: "active" });
    });
    expect(refreshOwners(filteredRefresh).length).toBeGreaterThan(0);
    for (const owners of refreshOwners(filteredRefresh)) {
      expect(owners).toEqual([firstOwner, secondOwner].sort());
    }
    expect(candidates()[1].path).toContain("after=next%2F%2B");
  });

  it("falls back to one owner when multi-owner replies are unsupported, then clears filters", async () => {
    const {
      state,
      firstOwner,
      secondOwner,
      client,
      controls,
      board,
      menu,
      toggleOwner,
      candidates,
      recorded,
      refreshOwners,
    } = await renderOwnerCandidates();
    await board().findByRole("link", { name: /First owner's ticket/ });
    fireEvent.keyDown(controls.getByRole("button", { name: "Filter tickets" }), {
      key: "ArrowDown",
    });
    fireEvent.click(await menu().findByRole("menuitem", { name: "Owner" }));
    fireEvent.click(await menu().findByRole("menuitemcheckbox", { name: `Sam ${secondOwner}` }));
    fireEvent.click(menu().getByRole("menuitemcheckbox", { name: `Sam ${firstOwner}` }));
    fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    await act(async () => {
      await client.refetchQueries({ queryKey: factoryKeys.board(PROJECT_ID), type: "active" });
    });
    const assertUnsupportedOwner = async (mode: "missing" | "different") => {
      state.ownerEcho = mode;
      await act(async () => {
        await client.refetchQueries({ queryKey: factoryKeys.board(PROJECT_ID), type: "active" });
      });
      expect(
        await controls.findByText(
          "This server can filter by one owner at a time. Kept the first selected owner.",
        ),
      ).toHaveAttribute("role", "status");
      expect(
        controls.getByRole("button", { name: "Filter tickets, 1 applied" }),
      ).toBeInTheDocument();
      await board().findByRole("link", { name: /Second owner's ticket/ });
      expect(board().queryByRole("link", { name: /First owner's ticket/ })).toBeNull();
      expect(board().getByRole("heading", { name: "Open1" })).toBeInTheDocument();
      state.ownerEcho = "valid";
      await toggleOwner(`Sam ${firstOwner}`);
      await board().findByRole("link", { name: /First owner's ticket/ });
      expect(
        controls.getByRole("button", { name: "Filter tickets, 2 applied" }),
      ).toBeInTheDocument();
    };
    await assertUnsupportedOwner("missing");
    await assertUnsupportedOwner("different");
    expect(candidates()).toHaveLength(1);
    fireEvent.keyDown(controls.getByRole("button", { name: /^Filter tickets/ }), {
      key: "ArrowDown",
    });
    fireEvent.click(await menu().findByRole("menuitem", { name: "Clear filters" }));
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(controls.getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
    const clearedRefresh = recorded.length;
    await act(async () => {
      await client.refetchQueries({ queryKey: factoryKeys.board(PROJECT_ID), type: "active" });
    });
    expect(refreshOwners(clearedRefresh).length).toBeGreaterThan(0);
    expect(refreshOwners(clearedRefresh).every((owners) => owners.length === 0)).toBe(true);
  });

  it("keeps an explicit choice when a link's two owners are refused after navigating", async () => {
    const { state, controls, menu, board } = await renderOwnerCandidates();
    await board().findByRole("link", { name: /First owner's ticket/ });
    fireEvent.keyDown(controls.getByRole("button", { name: /^Filter tickets/ }), {
      key: "ArrowDown",
    });
    fireEvent.click(await menu().findByRole("menuitem", { name: /^Ticket action/ }));
    fireEvent.click(await menu().findByRole("menuitemcheckbox", { name: "Needs you" }));
    fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    await waitFor(() =>
      expect(controls.getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible(),
    );

    // A link names two owners this server can't filter by, while the board stays mounted.
    state.ownerEcho = "missing";
    fireEvent.click(screen.getByRole("link", { name: "Open two-owner link" }));
    await waitFor(() => expect(screen.getByTestId("location")).toHaveTextContent("owner=sam"));
    await waitFor(() =>
      expect(
        screen.queryByText(
          "This server can filter by one owner at a time. Kept the first selected owner.",
        ),
      ).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await board().findByRole("link", { name: /First owner's ticket/ });
    expect(
      within(screen.getByRole("region", { name: "Board controls" })).getByRole("button", {
        name: "Filter tickets, 1 applied",
      }),
    ).toBeVisible();
  });

  it("drops an owner the viewer lost from the remembered choice, so it does not return with eligibility", async () => {
    const { state, client, firstOwner, controls, board, toggleOwner } =
      await renderOwnerCandidates();
    await board().findByRole("link", { name: /First owner's ticket/ });
    await toggleOwner(`Sam ${firstOwner}`);
    await waitFor(() =>
      expect(controls.getByRole("button", { name: "Filter tickets, 1 applied" })).toBeVisible(),
    );

    // Owner handoffs are turned off, then the board is left and reached again by a bare link.
    state.ownerHandoffs = false;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await board().findByRole("link", { name: /Second owner's ticket/ });
    expect(screen.getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();

    // Eligibility returns; the owner must not reappear from the remembered choice.
    state.ownerHandoffs = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await board().findByRole("link", { name: /Second owner's ticket/ });
    expect(screen.getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
  });

  it("keeps the one owner a refused two-owner choice falls back to, across an incidental Files replace", async () => {
    const { state, firstOwner, secondOwner, controls, board, toggleOwner } =
      await renderOwnerCandidates();
    await board().findByRole("link", { name: /First owner's ticket/ });
    let release!: () => void;
    state.hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    state.ownerEcho = "missing";
    await toggleOwner(`Sam ${firstOwner}`);
    await toggleOwner(`Sam ${secondOwner}`);
    // Opening Files replaces the entry with the same filters while the two-owner reads are held.
    fireEvent.click(screen.getByRole("tab", { name: "Files" }));
    await screen.findByRole("tabpanel", { name: "Files" });
    release();
    await controls.findByText(
      "This server can filter by one owner at a time. Kept the first selected owner.",
    );

    // A server that now takes both owners shows a stored two-owner choice as two applied.
    state.ownerEcho = "valid";
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    expect(await screen.findByText("Elsewhere")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Back to project" }));
    await board().findByRole("link", { name: /First owner's ticket/ });
    expect(
      within(screen.getByRole("region", { name: "Board controls" })).getByRole("button", {
        name: "Filter tickets, 1 applied",
      }),
    ).toBeVisible();
  });

  it("keeps Yours when a multi-owner reply rejects No owner", async () => {
    const { state, client, controls, toggleOwner, recorded, refreshOwners } =
      await renderOwnerCandidates();
    await toggleOwner("Yours");
    state.ownerEcho = "missing";
    await toggleOwner("No owner");
    await controls.findByText(
      "This server can filter by one owner at a time. Kept the first selected owner.",
    );
    const fallbackRefresh = recorded.length;
    await act(async () => {
      await client.refetchQueries({ queryKey: factoryKeys.board(PROJECT_ID), type: "active" });
    });
    expect(refreshOwners(fallbackRefresh).length).toBeGreaterThan(0);
    expect(refreshOwners(fallbackRefresh).every((owners) => owners.join() === identity.owner)).toBe(
      true,
    );
    state.ownerEcho = "valid";
    await toggleOwner("Yours");
  });

  it("clears exact owners when grouping, permission or handoff support changes", async () => {
    const { state, firstOwner, client, controls, menu, toggleOwner, candidates, recorded } =
      await renderOwnerCandidates();
    await toggleOwner(`Sam ${firstOwner}`);
    state.groups = [];
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    expect(await controls.findByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
    const before = recorded.length;
    state.groups = ["owner"];
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    await controls.findByRole("button", { name: "Group tickets into lanes" });
    expect(recorded.slice(before).some(({ path }) => /[?&]owner=/.test(path))).toBe(false);
    expect(candidates()).toHaveLength(1);
    await toggleOwner(`Sam ${firstOwner}`);
    state.permission = LEVEL_READ;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    fireEvent.keyDown(await controls.findByRole("button", { name: "Filter tickets" }), {
      key: "ArrowDown",
    });
    fireEvent.click(await menu().findByRole("menuitem", { name: "Owner" }));
    expect(menu().queryByRole("menuitemcheckbox", { name: `Sam ${firstOwner}` })).toBeNull();
    expect(menu().getByRole("menuitemcheckbox", { name: "Yours" })).toBeInTheDocument();
    expect(menu().queryByText(/Other owners are unavailable/)).toBeNull();
    fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    state.permission = LEVEL_MANAGE;
    state.ownerHandoffs = false;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    fireEvent.keyDown(controls.getByRole("button", { name: "Filter tickets" }), {
      key: "ArrowDown",
    });
    fireEvent.click(await menu().findByRole("menuitem", { name: "Owner" }));
    expect(menu().queryByRole("menuitemcheckbox", { name: `Sam ${firstOwner}` })).toBeNull();
    expect(menu().queryByText(/Other owners are unavailable/)).toBeNull();
    fireEvent.click(menu().getByRole("menuitemcheckbox", { name: "Yours" }));
    fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    expect(candidates()).toHaveLength(1);
  });

  it("groups by the server's owner lanes and filters each cell by its exact owner and stage", async () => {
    let releaseCounts = () => {};
    const countsHeld = new Promise<void>((resolve) => {
      releaseCounts = resolve;
    });
    const recorded = serveGroups({
      lanePages: [
        [
          { value: "sam@example.com" },
          { value: "pat@example.com" },
          { value: "BuildBot" },
          { value: "buildbot" },
          { value: "none" },
          { value: "", no_value: true },
        ],
      ],
      cells: {
        // None of these is on the stage columns' first page, which holds only the login ticket.
        "sam@example.com|open": [[ticket({ id: hexId(2), title: "Polish the header" })]],
        "none|done": [[ticket({ id: hexId(3), title: "Owner called none", stage_id: "done" })]],
        "|open": [[ticket({ id: hexId(4), title: "Filed for no one" })]],
        "pat@example.com|open": [[ticket()]],
        // Owner ids compare exactly, so ids differing only in case keep their own lanes.
        "BuildBot|open": [[ticket({ id: hexId(8), title: "Upper-case owner" })]],
        "buildbot|open": [[ticket({ id: hexId(9), title: "Lower-case owner" })]],
      },
      capped: ["pat@example.com|open"],
      level: LEVEL_MANAGE,
      override: async (_method, path) => {
        if (path.endsWith("/tickets/counts")) await countsHeld;
        return undefined;
      },
    });
    renderHome(true);
    await screen.findByRole("link", { name: /Fix the login redirect/ });
    fireEvent.keyDown(screen.getByRole("button", { name: "Group tickets into lanes" }), {
      key: "ArrowDown",
    });
    const options = await screen.findAllByRole("menuitemradio");
    expect(options.map((option) => option.textContent)).toEqual(["None", "Owner"]);
    fireEvent.click(screen.getByRole("menuitemradio", { name: "Owner" }));

    // Cells wait for their lane's counts: none is requested while the counts are outstanding.
    await waitFor(() =>
      expect(recorded.some(({ path }) => path.includes("/tickets/counts"))).toBe(true),
    );
    expect(await screen.findAllByLabelText("Loading Open")).toHaveLength(6);
    expect(recorded.filter(({ path }) => path.includes("owner="))).toEqual([]);
    releaseCounts();

    expect(
      await within(await laneCell("sam@example.com")).findByRole("link", {
        name: /Polish the header/,
      }),
    ).toBeInTheDocument();
    expect(laneLabels()).toEqual([
      "buildbot lane",
      "BuildBot lane",
      "none lane",
      "pat@example.com lane",
      "sam@example.com lane",
      "No owner lane",
    ]);
    const upper = await laneCell("BuildBot");
    await within(upper).findByRole("link", { name: /Upper-case owner/ });
    expect(within(upper).queryByRole("link", { name: /Lower-case owner/ })).toBeNull();
    await within(await laneCell("buildbot")).findByRole("link", { name: /Lower-case owner/ });
    await within(await laneCell("none", "Done")).findByRole("link", { name: /Owner called none/ });
    await within(await laneCell("No owner")).findByRole("link", { name: /Filed for no one/ });
    expect(await within(await laneCell("pat@example.com")).findByText("100+")).toBeInTheDocument();
    await within(await laneCell("pat@example.com")).findByRole("link", {
      name: /Fix the login redirect/,
    });
    // A cell the counts show empty says so without a request.
    expect(
      within(await laneCell("sam@example.com", "Done")).getByText("No tickets"),
    ).toBeInTheDocument();
    const pat = screen.getByRole("region", { name: "pat@example.com lane" });
    expect(within(pat).getByRole("button", { name: /pat@example\.com/ })).toHaveTextContent("100+");
    expect(screen.queryByTestId("factory-ticket-board")).toBeNull();
    // The grouped board keeps the Team tool in its rail.
    expect(screen.getAllByRole("tab", { name: "Team" })).toHaveLength(1);

    const paths = recorded.map(({ path }) => path);
    expect(paths).toContain(`${PROJECT}/tickets/lanes?group=owner`);
    expect(paths.filter((path) => path.includes("/tickets/counts"))).toEqual([
      countsPath(["buildbot", "BuildBot", "none", "pat@example.com", "sam@example.com", ""]),
    ]);
    expect(paths.filter((path) => path.includes("owner=")).toSorted()).toEqual(
      [
        cellPath("done", "owner", "none"),
        cellPath("open", "owner", ""),
        cellPath("open", "owner", "BuildBot"),
        cellPath("open", "owner", "buildbot"),
        cellPath("open", "owner", "pat@example.com"),
        cellPath("open", "owner", "sam@example.com"),
      ].toSorted(),
    );
  });

  it("marks grouped cards in a cancelled end stage as the stage columns do", async () => {
    serveGroups({
      lanePages: [[{ value: "pat@example.com" }]],
      cells: {
        "pat@example.com|cancelled": [
          [
            ticket({
              title: "Dropped ticket",
              stage_id: "cancelled",
              labels: [{ key: "priority", value: "Revisit the cancelled work" }],
            }),
          ],
        ],
      },
      stages: [
        { id: "open", name: "Open", is_complete: false, outcome: null },
        { id: "cancelled", name: "Cancelled", is_complete: true, outcome: "cancelled" },
      ],
    });
    renderHome(true);
    await chooseGroup("Group tickets into lanes", "Owner");
    const card = await within(await laneCell("pat@example.com", "Cancelled")).findByRole("link", {
      name: /Dropped ticket/,
    });
    expect(card).toHaveAttribute("data-cancelled");
    expect(card.parentElement!.querySelector(".lucide-tag")).toBeNull();
    expect(within(card.parentElement!).queryByRole("img")).toBeNull();
  });

  it("folds end stages into Finished in every lane, reading none of their cells until opened", async () => {
    const recorded = serveGroups({
      lanePages: [[{ value: "pat@example.com" }, { value: "sam@example.com" }]],
      cells: {
        "pat@example.com|cancelled": [[ticket({ title: "Dropped ticket", stage_id: "cancelled" })]],
      },
      capped: ["pat@example.com|merged"],
      stages: [
        { id: "open", name: "Open", is_complete: false, outcome: null },
        { id: "merged", name: "Merged", is_complete: true, outcome: "done" },
        { id: "cancelled", name: "Cancelled", is_complete: true, outcome: "cancelled" },
      ],
      override: (_method, path) =>
        path === `${PROJECT}/tickets/summary`
          ? [
              200,
              {
                stages: [
                  { id: "open", count: 0, more: false },
                  { id: "merged", count: 100, more: true },
                  { id: "cancelled", count: 1, more: false },
                ],
              },
            ]
          : undefined,
    });
    const endCellReads = () =>
      recorded.filter(
        (request) =>
          request.path.includes("owner=") && /stage_id=(merged|cancelled)/.test(request.path),
      ).length;
    renderHome(true);
    await chooseGroup("Group tickets into lanes", "Owner");
    const open = await screen.findByRole("button", { name: "Finished: 100+ Merged, 1 Cancelled" });
    expect(open).toHaveTextContent("101+");
    const pat = await screen.findByRole("region", { name: "pat@example.com lane" });
    expect(
      await within(pat).findByRole("group", { name: "Finished: 100+ Merged, 1 Cancelled" }),
    ).toHaveTextContent("101+");
    // Each lane sums its own counts, not the board's.
    const sam = screen.getByRole("region", { name: "sam@example.com lane" });
    expect(
      await within(sam).findByRole("group", { name: "Finished: 0 Merged, 0 Cancelled" }),
    ).toHaveTextContent("0");
    expect(within(pat).queryByRole("group", { name: "Merged" })).toBeNull();
    expect(endCellReads()).toBe(0);
    // Opening Finished mounts the end cells, and focus moves to the one control that folds it.
    fireEvent.click(open);
    const cancelled = await laneCell("pat@example.com", "Cancelled");
    expect(await within(cancelled).findByRole("link", { name: /Dropped ticket/ })).toBeVisible();
    const fold = screen.getAllByRole("button", { name: "Fold finished stages" });
    expect(fold).toHaveLength(1);
    await waitFor(() => expect(fold[0]).toHaveFocus());
    const readsOpen = endCellReads();
    expect(readsOpen).toBeGreaterThan(0);
    // Folding again unmounts them, reads nothing more, and gives focus back to Finished.
    fireEvent.click(fold[0]);
    const reopen = await screen.findByRole("button", { name: /^Finished: / });
    await waitFor(() => expect(reopen).toHaveFocus());
    expect(within(pat).queryByRole("group", { name: "Cancelled" })).toBeNull();
    expect(endCellReads()).toBe(readsOpen);
    // The stage columns keep the same choice: Finished opened here stays open there.
    fireEvent.click(reopen);
    await chooseGroup("Group: Owner", "None");
    expect(await screen.findByRole("region", { name: "Merged" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Cancelled" })).toBeInTheDocument();
    expect(screen.queryByTestId("factory-lane-finished")).toBeNull();
  });

  it("shows search results instead of a selected grouping", async () => {
    serveGroups({
      lanePages: [[{ value: "pat@example.com" }]],
      cells: { "pat@example.com|open": [[ticket()]] },
      level: LEVEL_MANAGE,
      override: (_method, path) =>
        path.endsWith("/tickets/search")
          ? [
              200,
              {
                data: [
                  {
                    ...ticket(),
                    match: { field: "description", snippet: "The login redirect is broken" },
                  },
                ],
                next_cursor: null,
              },
            ]
          : undefined,
    });
    renderHome(true);
    await chooseGroup("Group tickets into lanes", "Owner");
    expect(await screen.findByTestId("factory-ticket-groups")).toBeInTheDocument();

    act(() => useProjectBoardSearchStore.getState().setQuery("login"));
    expect(
      await screen.findByRole("region", { name: "Ticket search results" }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("factory-ticket-groups")).toBeNull();
    expect(screen.queryByRole("button", { name: "Group: Owner" })).toBeNull();
    expect(screen.getAllByRole("tab", { name: "Team" })).toHaveLength(1);

    act(() => useProjectBoardSearchStore.getState().setQuery(""));
    expect(await screen.findByRole("button", { name: "Group: Owner" })).toBeInTheDocument();
    expect(await screen.findByRole("region", { name: "pat@example.com lane" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Ticket search results" })).toBeNull();
  });

  it("pages each cell on its own and starts every cell again when the grouping changes", async () => {
    let nextPageDown = true;
    const patNext = cellCursor("owner", "pat@example.com|open", 1);
    const recorded = serveGroups({
      lanePages: [[{ value: "pat@example.com" }, { value: "sam@example.com" }]],
      cells: {
        "pat@example.com|open": [
          [ticket({ title: "Pat's first" })],
          [ticket({ id: hexId(5), title: "Pat's second" })],
        ],
        "sam@example.com|open": [
          [ticket({ id: hexId(6), title: "Sam's first" })],
          [ticket({ id: hexId(7), title: "Sam's second" })],
        ],
        // A page can come back empty while the cell has more.
        "sam@example.com|done": [
          [],
          [ticket({ id: hexId(10), title: "Sam's finished", stage_id: "done" })],
        ],
      },
      override: (_method, path, url) =>
        nextPageDown && path.endsWith("/tickets") && url.searchParams.get("after") === patNext
          ? [500, { error: { message: "Temporarily unavailable" } }]
          : undefined,
    });
    // Retries on, as in the app, without delay here.
    const client = renderHome(true, undefined, {
      client: new QueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } }),
    });
    await chooseGroup("Group tickets into lanes", "Owner");
    const pat = await laneCell("pat@example.com");
    const first = await within(pat).findByRole("link", { name: /Pat's first/ });
    // A failed next page keeps the cell's cards, and Try again resumes from the same cursor.
    fireEvent.click(within(pat).getByRole("button", { name: "Load more" }));
    expect(await within(pat).findByRole("alert")).toHaveTextContent("Couldn’t load more tickets.");
    expect(within(pat).getByRole("link", { name: /Pat's first/ })).toBe(first);
    // The failed page was retried automatically before the error showed.
    const failedPage = cellPath("open", "owner", "pat@example.com", patNext);
    expect(recorded.filter(({ path }) => path === failedPage)).toHaveLength(4);
    nextPageDown = false;
    fireEvent.click(within(pat).getByRole("button", { name: "Try again" }));
    expect(await within(pat).findByRole("link", { name: /Pat's second/ })).toBeInTheDocument();
    expect(within(pat).getAllByTestId("factory-ticket-card")).toHaveLength(2);
    expect(within(pat).queryByRole("alert")).toBeNull();
    expect(within(pat).queryByRole("button", { name: "Load more" })).toBeNull();
    const sam = await laneCell("sam@example.com");
    expect(within(sam).getByRole("link", { name: /Sam's first/ })).toBeInTheDocument();
    expect(within(sam).queryByRole("link", { name: /Sam's second/ })).toBeNull();
    expect(within(sam).getByRole("button", { name: "Load more" })).toBeInTheDocument();
    const paths = () => recorded.map(({ path }) => path);
    const samOpenPaged = () =>
      paths().filter((path) => {
        const url = new URL(path, "http://localhost");
        const cell = url.searchParams.get("owner") === "sam@example.com";
        return cell && url.searchParams.get("stage_id") === "open" && url.searchParams.has("after");
      });
    expect(samOpenPaged()).toEqual([]);
    // The other cell pages with its own cursor; reusing Pat's would be refused.
    fireEvent.click(within(sam).getByRole("button", { name: "Load more" }));
    expect(await within(sam).findByRole("link", { name: /Sam's second/ })).toBeInTheDocument();
    expect(samOpenPaged()).toEqual([
      cellPath("open", "owner", "sam@example.com", cellCursor("owner", "sam@example.com|open", 1)),
    ]);
    const samDone = await laneCell("sam@example.com", "Done");
    expect(within(samDone).getByText("No tickets yet")).toBeInTheDocument();
    fireEvent.click(within(samDone).getByRole("button", { name: "Load more" }));
    expect(
      await within(samDone).findByRole("link", { name: /Sam's finished/ }),
    ).toBeInTheDocument();
    expect(within(samDone).queryByText("No tickets yet")).toBeNull();

    const grouped = {
      queryKey: [...factoryKeys.boardView(PROJECT_ID, null, {}), "group"],
    };
    expect(client.getQueryCache().findAll(grouped).length).toBeGreaterThan(0);
    await chooseGroup("Group: Owner", "None");
    await screen.findByTestId("factory-ticket-board");
    await waitFor(() => expect(client.getQueryCache().findAll(grouped)).toEqual([]));
    await chooseGroup("Group tickets into lanes", "Owner");
    const again = await laneCell("pat@example.com");
    await within(again).findByRole("link", { name: /Pat's first/ });
    expect(within(again).queryByRole("link", { name: /Pat's second/ })).toBeNull();
    const firstPage = cellPath("open", "owner", "pat@example.com");
    expect(paths().filter((path) => path === firstPage)).toHaveLength(2);
  });

  it("opens the first eight lanes and loads a later lane's counts and cells when opened", async () => {
    const owners: TicketGroupLane[] = Array.from({ length: 10 }, (_, index) => ({
      value: `owner${String(index + 1).padStart(2, "0")}@example.com`,
    }));
    // A value that names an Object property still starts collapsed past the eighth lane.
    owners[9] = { value: "constructor" };
    const ninthOwner = owners[8].value;
    const recorded = serveGroups({
      // The second page repeats the ninth lane, as a refetch over shifted pages can.
      lanePages: [owners.slice(0, 9), [owners[8], owners[9], { value: "", no_value: true }]],
      cells: {
        [`${ninthOwner}|open`]: [[ticket({ id: hexId(20), title: "Ninth owner's ticket" })]],
      },
    });
    const client = renderHome(true);
    await chooseGroup("Group tickets into lanes", "Owner");
    const ninth = await screen.findByRole("region", { name: `${ninthOwner} lane` });
    expect(laneLabels()).toEqual(owners.slice(0, 9).map((owner) => `${owner.value} lane`));
    for (const owner of owners.slice(0, 8)) {
      const lane = screen.getByRole("region", { name: `${owner.value} lane` });
      expect(within(lane).getByRole("button", { name: /owner/ })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
    }
    const toggle = within(ninth).getByRole("button", { name: /owner09/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(within(ninth).queryByRole("group", { name: "Open" })).toBeNull();
    const paths = () => recorded.map(({ path }) => path);
    const counted = () => paths().filter((path) => path.includes("/tickets/counts"));
    const firstEight = owners.slice(0, 8).map((owner) => owner.value);
    await waitFor(() => expect(counted()).toEqual([countsPath(firstEight)]));
    const ninthCells = () =>
      paths().filter(
        (path) => new URL(path, "http://localhost").searchParams.get("owner") === ninthOwner,
      );
    expect(ninthCells()).toEqual([]);

    // Closing one of the first lanes takes it out of the shared count, refreshes included.
    const firstLane = screen.getByRole("region", { name: `${owners[0].value} lane` });
    fireEvent.click(within(firstLane).getByRole("button", { name: /owner01/ }));
    const lastSeven = countsPath(firstEight.slice(1));
    await waitFor(() => expect(counted()).toContain(lastSeven));
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT_ID) });
    });
    expect(counted().filter((path) => path === lastSeven)).toHaveLength(2);
    expect(counted().filter((path) => path.includes("owner01"))).toHaveLength(1);

    fireEvent.click(toggle);
    await within(await laneCell(ninthOwner)).findByRole("link", { name: /Ninth owner's ticket/ });
    expect(counted()).toContain(countsPath([ninthOwner]));
    await waitFor(() => expect(toggle).toHaveTextContent(`${ninthOwner}1`));

    fireEvent.click(screen.getByRole("button", { name: "Load more lanes" }));
    await screen.findByRole("region", { name: "No owner lane" });
    expect(laneLabels()).toEqual([
      ...owners.slice(0, 9).map((owner) => `${owner.value} lane`),
      "constructor lane",
      "No owner lane",
    ]);
    expect(paths()).toContain(
      `${PROJECT}/tickets/lanes?${new URLSearchParams({ group: "owner", after: laneCursor("owner", 1) })}`,
    );
    for (const name of ["constructor", "No owner"]) {
      const lane = screen.getByRole("region", { name: `${name} lane` });
      expect(within(lane).getByRole("button", { name: new RegExp(name) })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
    }
    expect(screen.queryByRole("button", { name: "Load more lanes" })).toBeNull();
    expect(paths().filter((path) => path.includes("constructor"))).toEqual([]);
  });

  it("keeps each lane open or collapsed, and its tickets shown, when a refresh adds a lane", async () => {
    const owners: TicketGroupLane[] = Array.from({ length: 9 }, (_, index) => ({
      value: `owner${index + 1}@example.com`,
    }));
    const lanePages = [owners];
    let answerOwnCounts = () => {};
    const recorded = serveGroups({
      lanePages,
      cells: {
        "owner8@example.com|open": [[ticket({ id: hexId(16), title: "Owner 8's ticket" })]],
      },
      override: (_method, path, url) =>
        path.endsWith("/tickets/counts") &&
        url.searchParams.getAll("value").join() === "owner8@example.com"
          ? new Promise<undefined>((resolve) => {
              answerOwnCounts = () => resolve(undefined);
            })
          : undefined,
    });
    const client = renderHome(true);
    await chooseGroup("Group tickets into lanes", "Owner");
    await screen.findByRole("region", { name: "owner9@example.com lane" });
    const eighthCard = () =>
      screen
        .getByRole("region", { name: "owner8@example.com lane" })
        .querySelector('[data-testid="factory-ticket-card"]');
    await waitFor(() => expect(eighthCard()).not.toBeNull());
    const expanded = (owner: string) =>
      within(screen.getByRole("region", { name: `${owner}@example.com lane` }))
        .getByRole("button", { name: new RegExp(owner) })
        .getAttribute("aria-expanded");
    expect([expanded("owner8"), expanded("owner9")]).toEqual(["true", "false"]);

    // A new owner sorts first, so the eighth lane moves to ninth place.
    lanePages[0] = [{ value: "owner0@example.com" }, ...owners];
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT_ID) });
    });
    await screen.findByRole("region", { name: "owner0@example.com lane" });
    expect([expanded("owner0"), expanded("owner8"), expanded("owner9")]).toEqual([
      "true",
      "true",
      "false",
    ]);
    // The shared request still takes at most eight lanes; the one past it counts itself.
    await waitFor(() =>
      expect(recorded.map(({ path }) => path)).toContain(countsPath(["owner8@example.com"])),
    );
    // While that count is out, the lane keeps the tickets it already shows.
    const eighth = within(await laneCell("owner8@example.com"));
    expect(eighth.getByRole("link", { name: /Owner 8's ticket/ })).toBeInTheDocument();
    expect(eighth.queryByLabelText("Loading Open")).toBeNull();
    answerOwnCounts();
    const heading = within(screen.getByRole("region", { name: "owner8@example.com lane" }));
    await waitFor(() =>
      expect(heading.getByRole("button", { name: /owner8/ })).toHaveTextContent(
        "owner8@example.com1",
      ),
    );
    expect(eighth.getByRole("link", { name: /Owner 8's ticket/ })).toBeInTheDocument();
  });

  // Guards startup availability and capability fallbacks across the identity HTTP boundary.
  it.each([
    { filters: false, groups: ["owner"], reported: "filters false" },
    { filters: null, groups: ["owner"], reported: "filters omitted" },
    { filters: true, groups: [], reported: "owner absent" },
    { filters: true, groups: ["owner"], pending: true, reported: "identity pending" },
    {
      filters: true,
      groups: ["owner"],
      pending: true,
      actions: false,
      reported: "older server, identity pending",
    },
  ])(
    "keeps the board usable while gating action filters by identity and capabilities ($reported)",
    async ({ filters, groups, pending = false, actions = true }) => {
      // A fresh startup uses the real identity cache and hooks, with only HTTP held pending.
      vi.resetModules();
      vi.doUnmock("@/lib/identity");
      const { FactoryProjectGate } = await import("./FactoryTicketBoard");
      const { CapabilitiesProvider: StartupCapabilities } =
        await import("@/lib/CapabilitiesContext");
      let answerIdentity!: (reply: Reply) => void;
      const identityReply = new Promise<Reply>((resolve) => {
        answerIdentity = resolve;
      });
      const recorded = serve({
        owned: true,
        level: LEVEL_READ,
        extraSettings: () => ({
          ticket_filters: filters ?? undefined,
          ticket_filter_groups: groups,
          ticket_action_filters: actions
            ? { needs: ["you", "input"], unknown_counts: true }
            : undefined,
        }),
        override: (method, path, _body, url) => {
          if (path === "/v1/me" && pending) return identityReply;
          const needs = url.searchParams.get("needs");
          if (method === "GET" && path.endsWith("/tickets") && needs) {
            return [
              200,
              {
                data:
                  url.searchParams.get("stage_id") === "open"
                    ? [ticket({ title: needs === "you" ? "Routed ask" : "Open ask" })]
                    : [],
                next_cursor: null,
              },
            ];
          }
          return undefined;
        },
      });
      render(
        <QueryClientProvider
          client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
        >
          <StartupCapabilities
            info={{ ...FALLBACK_SERVER_INFO, features: { factory: true }, factory_available: true }}
          >
            <TooltipProvider>
              <MemoryRouter>
                <FactoryProjectGate projectName="Payments" searchQuery="" sessionsBoard={null} />
              </MemoryRouter>
            </TooltipProvider>
          </StartupCapabilities>
        </QueryClientProvider>,
      );
      await screen.findByRole("link", { name: /Fix the login redirect/ });
      const funnel = () => screen.queryByRole("button", { name: /^Filter tickets/ });
      if (pending) {
        expect(funnel()).toBeNull();
        expect(recorded.filter(({ path }) => /[?&](needs|owner)=/.test(path))).toEqual([]);
        await act(async () => answerIdentity([200, { user_id: "owner@example.com" }]));
      }
      if (!actions) {
        expect(funnel()).toBeNull();
        expect(recorded.filter(({ path }) => /[?&](needs|owner)=/.test(path))).toEqual([]);
        return;
      }
      fireEvent.keyDown(await screen.findByRole("button", { name: "Filter tickets" }), {
        key: "ArrowDown",
      });
      const categories = await screen.findAllByRole("menuitem");
      if (filters !== true || !groups.includes("owner")) {
        expect(screen.queryByRole("button", { name: "Group tickets into lanes" })).toBeNull();
        expect(categories.map((item) => item.textContent)).toEqual(["Ticket action"]);
      } else {
        fireEvent.click(screen.getByRole("menuitem", { name: "Owner" }));
        // The signed-in person's avatar marks the filter for their own tickets.
        const yours = await screen.findByRole("menuitemcheckbox", { name: "Yours" });
        expect(within(yours).getByTestId("factory-avatar")).toHaveTextContent(/^O$/);
      }
      fireEvent.keyDown(screen.getAllByRole("menu").at(-1)!, { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
      await toggleFilter("Ticket action", "Needs you");
      await screen.findByRole("link", { name: /Routed ask/ });
      await toggleFilter("Ticket action", "Needs input");
      await screen.findByRole("link", { name: /Open ask/ });
      // The server takes one ask filter, so Needs input replaced Needs you.
      expect(screen.getByRole("button", { name: "Filter tickets, 1 applied" })).toBeInTheDocument();
      // Picking it again clears it and brings back the whole board.
      await toggleFilter("Ticket action", "Needs input");
      await screen.findByRole("link", { name: /Fix the login redirect/ });
      expect(screen.queryByRole("link", { name: /Open ask/ })).toBeNull();
      expect(screen.getByRole("button", { name: "Filter tickets" })).toBeInTheDocument();
      const grouped = /\/tickets\/(lanes|counts)|[?&]owner=/;
      expect(recorded.filter(({ path }) => grouped.test(path))).toEqual([]);
    },
  );

  it.each(["lanes", "counts", "cell"] as const)(
    "drops Owner and returns to the stage columns when a %s request refuses it",
    async (refused) => {
      let exact = ["owner"];
      const refuses = (path: string, url: URL) =>
        ({
          lanes: path.endsWith("/tickets/lanes"),
          counts: path.endsWith("/tickets/counts"),
          cell: path.endsWith("/tickets") && url.searchParams.has("owner"),
        })[refused];
      const message = "Filtering by owner isn't available on this database yet";
      const recorded = serveGroups({
        lanePages: [[{ value: "pat@example.com" }]],
        cells: { "pat@example.com|open": [[ticket({ title: "Pat's ticket" })]] },
        groups: () => exact,
        override: (_method, path, url) =>
          !exact.includes("owner") && refuses(path, url)
            ? [409, { error: { code: "conflict", message } }]
            : undefined,
      });
      // Retries on, as in the app: a refusal must not be retried before falling back.
      const client = new QueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } });
      renderHome(true, undefined, { client });
      await screen.findByRole("link", { name: /Fix the login redirect/ });
      // The server stops comparing owners exactly while the board's settings still list Owner.
      exact = [];
      await chooseGroup("Group tickets into lanes", "Owner");
      await waitFor(() => expect(screen.queryByTestId("factory-ticket-groups")).toBeNull());
      const refusals = recorded.filter(({ path }) =>
        refuses(path.split("?")[0], new URL(path, "http://localhost")),
      );
      expect(refusals).toHaveLength(1);
      const lane = await screen.findByRole("region", { name: "Open" });
      expect(
        within(lane).getByRole("link", { name: /Fix the login redirect/ }),
      ).toBeInTheDocument();
      // With no grouping left to offer, the Group menu goes.
      expect(screen.queryByRole("button", { name: /Group/ })).toBeNull();

      // Owner comes back on a later settings read; the board stays on its stage columns.
      exact = ["owner"];
      await act(async () => {
        await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
      });
      fireEvent.keyDown(await screen.findByRole("button", { name: "Group tickets into lanes" }), {
        key: "ArrowDown",
      });
      expect(await screen.findByRole("menuitemradio", { name: "Owner" })).toBeInTheDocument();
      expect(screen.queryByTestId("factory-ticket-groups")).toBeNull();
    },
  );

  it("keeps the chosen grouping through settings that omit the filter fields", async () => {
    let reported = true;
    serveGroups({
      lanePages: [[{ value: "pat@example.com" }]],
      cells: { "pat@example.com|open": [[ticket()]] },
      filters: () => (reported ? true : null),
      groups: () => (reported ? ["owner"] : undefined),
    });
    const client = renderHome(true);
    await chooseGroup("Group tickets into lanes", "Owner");
    await screen.findByTestId("factory-ticket-groups");
    // An older replica answers without the fields: the grouping is hidden, not forgotten.
    reported = false;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    await waitFor(() => expect(screen.queryByTestId("factory-ticket-groups")).toBeNull());
    expect(screen.queryByRole("button", { name: /Group/ })).toBeNull();
    reported = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    });
    expect(await screen.findByTestId("factory-ticket-groups")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Group: Owner" })).toBeInTheDocument();
  });

  it.each(["None", "Try again"] as const)(
    "keeps a refused grouping and its error when the settings re-read fails, then leaves it by %s",
    async (way) => {
      let exact = ["owner"];
      let settingsDown = false;
      serveGroups({
        lanePages: [[{ value: "pat@example.com" }]],
        groups: () => exact,
        override: (_method, path) => {
          if (settingsDown && path.endsWith("/factory"))
            return [500, { error: { message: "Down" } }];
          return !exact.includes("owner") && path.endsWith("/tickets/lanes")
            ? [409, { error: { code: "conflict", message: "Owner isn't available" } }]
            : undefined;
        },
      });
      renderHome(true);
      await screen.findByRole("link", { name: /Fix the login redirect/ });
      exact = [];
      settingsDown = true;
      await chooseGroup("Group tickets into lanes", "Owner");
      // Without fresh settings the board can't tell the grouping is gone, so it keeps it with
      // its error. None returns to the stage columns; so does Try again once the settings
      // answer, since their list no longer has Owner.
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("Couldn’t load the lanes.");
      expect(screen.getByTestId("factory-ticket-groups")).toBeInTheDocument();
      if (way === "None") {
        await chooseGroup("Group: Owner", "None");
      } else {
        settingsDown = false;
        fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
      }
      expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
      expect(screen.queryByTestId("factory-ticket-groups")).toBeNull();
    },
  );

  it("re-reads settings once for a burst of refusals, discarding an older read", async () => {
    let exact = ["owner"];
    let releaseStale = () => {};
    let holdNextSettings = false;
    let staleGroups: string[] | null = null;
    let staleAnswered = false;
    const recorded = serveGroups({
      lanePages: [[{ value: "pat@example.com" }, { value: "sam@example.com" }]],
      cells: Object.fromEntries(
        ["pat@example.com", "sam@example.com"].flatMap((owner) =>
          STAGE_IDS.map((stage) => [`${owner}|${stage}`, [[ticket({ stage_id: stage })]]]),
        ),
      ),
      groups: () => {
        // The held read answers with the groups it saw when it was sent.
        if (staleGroups === null) return exact;
        const seen = staleGroups;
        staleGroups = null;
        staleAnswered = true;
        return seen;
      },
      override: async (_method, path, url) => {
        if (path.endsWith("/factory") && holdNextSettings) {
          holdNextSettings = false;
          const seen = exact;
          await new Promise<void>((resolve) => {
            releaseStale = resolve;
          });
          staleGroups = seen;
          return undefined;
        }
        const ownerCell = path.endsWith("/tickets") && url.searchParams.has("owner");
        return !exact.includes("owner") && ownerCell
          ? [409, { error: { code: "conflict", message: "Owner isn't available" } }]
          : undefined;
      },
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } });
    renderHome(true, undefined, { client });
    await screen.findByRole("link", { name: /Fix the login redirect/ });
    const settingsReads = () => recorded.filter(({ path }) => path === `${PROJECT}/factory`).length;
    // A settings read starts while Owner is still listed, and its answer is held.
    holdNextSettings = true;
    void client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
    await waitFor(() => expect(settingsReads()).toBe(2));
    exact = [];
    // All four cells refuse Owner at once.
    await chooseGroup("Group tickets into lanes", "Owner");
    await waitFor(() => expect(screen.queryByTestId("factory-ticket-groups")).toBeNull());
    expect(recorded.filter(({ path }) => path.includes("owner="))).toHaveLength(4);
    expect(settingsReads()).toBe(3);
    // The older read finishes last, still listing Owner; its answer is discarded.
    releaseStale();
    await waitFor(() => expect(staleAnswered).toBe(true));
    // One more task lets the client read the held reply's body before the checks.
    await act(async () => {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(screen.queryByTestId("factory-ticket-groups")).toBeNull();
    // Had the older read won, the menu would offer Owner again.
    expect(screen.queryByRole("button", { name: /Group/ })).toBeNull();
  });

  it("drops a grouped read that answers after the board leaves its grouping", async () => {
    let answerLate = () => {};
    let holdFirst = true;
    const recorded = serveGroups({
      lanePages: [[{ value: "pat@example.com" }]],
      cells: { "pat@example.com|open": [[ticket({ id: hexId(13), title: "Fresh ticket" })]] },
      override: (_method, path, url) => {
        const cell = url.searchParams.has("owner") && url.searchParams.get("stage_id") === "open";
        if (!holdFirst || path !== `${PROJECT}/tickets` || !cell) return undefined;
        holdFirst = false;
        const late = ticket({ id: hexId(14), title: "Late ticket" });
        return new Promise<Reply>((resolve) => {
          answerLate = () => resolve([200, { object: "list", data: [late], next_cursor: null }]);
        });
      },
    });
    const client = renderHome(true);
    const cellRequests = () =>
      recorded.filter(({ path }) => path === cellPath("open", "owner", "pat@example.com"));
    await chooseGroup("Group tickets into lanes", "Owner");
    await waitFor(() => expect(cellRequests()).toHaveLength(1));
    // Leave the grouping and come back while its first cell read is still out.
    const grouped = {
      queryKey: [...factoryKeys.boardView(PROJECT_ID, null, {}), "group"],
    };
    expect(client.getQueryCache().findAll(grouped).length).toBeGreaterThan(0);
    await chooseGroup("Group: Owner", "None");
    await screen.findByRole("link", { name: /Fix the login redirect/ });
    await waitFor(() => expect(client.getQueryCache().findAll(grouped)).toEqual([]));
    await chooseGroup("Group tickets into lanes", "Owner");
    const cell = await laneCell("pat@example.com");
    expect(await within(cell).findByRole("link", { name: /Fresh ticket/ })).toBeInTheDocument();
    expect(cellRequests()).toHaveLength(2);
    // The abandoned read answers only now; its ticket never shows.
    await act(async () => {
      answerLate();
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(screen.queryByRole("link", { name: /Late ticket/ })).toBeNull();
    expect(within(cell).getAllByTestId("factory-ticket-card")).toHaveLength(1);
  });

  it("starts a reopened lane's cells from the first page while a next page is out", async () => {
    let answerNext = () => {};
    const patNext = cellCursor("owner", "pat@example.com|open", 1);
    const recorded = serveGroups({
      lanePages: [[{ value: "pat@example.com" }]],
      cells: {
        "pat@example.com|open": [
          [ticket({ title: "Pat's first" })],
          [ticket({ id: hexId(15), title: "Pat's second" })],
        ],
      },
      override: (_method, path, url) =>
        path === `${PROJECT}/tickets` && url.searchParams.get("after") === patNext
          ? new Promise<undefined>((resolve) => {
              answerNext = () => resolve(undefined);
            })
          : undefined,
    });
    renderHome(true);
    const reads = (after?: string) =>
      recorded.filter(({ path }) => path === cellPath("open", "owner", "pat@example.com", after));
    await chooseGroup("Group tickets into lanes", "Owner");
    const lane = await screen.findByRole("region", { name: "pat@example.com lane" });
    const cell = await laneCell("pat@example.com");
    await within(cell).findByRole("link", { name: /Pat's first/ });
    fireEvent.click(within(cell).getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(reads(patNext)).toHaveLength(1));
    // Close and reopen the lane while that page is still out.
    const toggle = within(lane).getByRole("button", { name: /pat@example\.com/ });
    fireEvent.click(toggle);
    await waitFor(() => expect(within(lane).queryByRole("group", { name: "Open" })).toBeNull());
    fireEvent.click(toggle);
    const reopened = await laneCell("pat@example.com");
    await within(reopened).findByRole("link", { name: /Pat's first/ });
    expect(reads()).toHaveLength(2);
    // The abandoned next page answers now, and isn't appended.
    await act(async () => {
      answerNext();
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(within(reopened).queryByRole("link", { name: /Pat's second/ })).toBeNull();
    expect(within(reopened).getAllByTestId("factory-ticket-card")).toHaveLength(1);
  });

  it("keeps loaded lanes when the next lanes page fails, and retries it", async () => {
    let lanesDown = true;
    const recorded = serveGroups({
      lanePages: [[{ value: "pat@example.com" }], [{ value: "sam@example.com" }]],
      override: (_method, path, url) =>
        lanesDown && path.endsWith("/tickets/lanes") && url.searchParams.has("after")
          ? [500, { error: { message: "Temporarily unavailable" } }]
          : undefined,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } });
    renderHome(true, undefined, { client });
    await chooseGroup("Group tickets into lanes", "Owner");
    await screen.findByRole("region", { name: "pat@example.com lane" });
    fireEvent.click(screen.getByRole("button", { name: "Load more lanes" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t load more lanes.");
    expect(laneLabels()).toEqual(["pat@example.com lane"]);
    const next = `${PROJECT}/tickets/lanes?${new URLSearchParams({ group: "owner", after: laneCursor("owner", 1) })}`;
    expect(recorded.filter(({ path }) => path === next)).toHaveLength(4);
    lanesDown = false;
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("region", { name: "sam@example.com lane" })).toBeInTheDocument();
    expect(laneLabels()).toEqual(["pat@example.com lane", "sam@example.com lane"]);
  });

  it("starts the lanes again from their first page when the grouping returns while more are out", async () => {
    let answerNext = () => {};
    const nextLanes = laneCursor("owner", 1);
    const recorded = serveGroups({
      lanePages: [[{ value: "pat@example.com" }], [{ value: "sam@example.com" }]],
      override: (_method, path, url) =>
        path.endsWith("/tickets/lanes") && url.searchParams.get("after") === nextLanes
          ? new Promise<undefined>((resolve) => {
              answerNext = () => resolve(undefined);
            })
          : undefined,
    });
    const client = renderHome(true);
    const lanesRead = (after?: string) => {
      const query = new URLSearchParams({ group: "owner", ...(after && { after }) });
      return recorded.filter(({ path }) => path === `${PROJECT}/tickets/lanes?${query}`);
    };
    await chooseGroup("Group tickets into lanes", "Owner");
    await screen.findByRole("region", { name: "pat@example.com lane" });
    fireEvent.click(screen.getByRole("button", { name: "Load more lanes" }));
    await waitFor(() => expect(lanesRead(nextLanes)).toHaveLength(1));
    // Leave the grouping and come back while that page is still out.
    const grouped = {
      queryKey: [...factoryKeys.boardView(PROJECT_ID, null, {}), "group"],
    };
    expect(client.getQueryCache().findAll(grouped).length).toBeGreaterThan(0);
    await chooseGroup("Group: Owner", "None");
    await screen.findByTestId("factory-ticket-board");
    await waitFor(() => expect(client.getQueryCache().findAll(grouped)).toEqual([]));
    await chooseGroup("Group tickets into lanes", "Owner");
    await screen.findByRole("region", { name: "pat@example.com lane" });
    expect(lanesRead()).toHaveLength(2);
    // The abandoned page answers now, and isn't appended.
    await act(async () => {
      answerNext();
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(laneLabels()).toEqual(["pat@example.com lane"]);
  });

  it("drops Owner when a later lane's own counts refuse it", async () => {
    let exact = ["owner"];
    const owners = Array.from({ length: 9 }, (_, index) => ({
      value: `owner${index + 1}@example.com`,
    }));
    serveGroups({
      lanePages: [owners],
      groups: () => exact,
      override: (_method, path, url) =>
        !exact.includes("owner") &&
        path.endsWith("/tickets/counts") &&
        url.searchParams.getAll("value").length === 1
          ? [409, { error: { code: "conflict", message: "Owner isn't available" } }]
          : undefined,
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } });
    renderHome(true, undefined, { client });
    await chooseGroup("Group tickets into lanes", "Owner");
    const ninth = await screen.findByRole("region", { name: "owner9@example.com lane" });
    exact = [];
    fireEvent.click(within(ninth).getByRole("button", { name: /owner9/ }));
    await waitFor(() => expect(screen.queryByTestId("factory-ticket-groups")).toBeNull());
    expect(await screen.findByRole("region", { name: "Open" })).toBeInTheDocument();
  });

  it("shows a failed lane count with a retry and keeps the lane's tickets", async () => {
    let countsDown = true;
    const recorded = serveGroups({
      lanePages: [[{ value: "pat@example.com" }]],
      cells: { "pat@example.com|open": [[ticket()]] },
      override: (_method, path) =>
        countsDown && path.endsWith("/tickets/counts")
          ? [500, { error: { message: "Temporarily unavailable" } }]
          : undefined,
    });
    // Retries on, as in the app: the server error is retried, here without delay, before it shows.
    const client = new QueryClient({
      defaultOptions: { queries: { retry: 3, retryDelay: 0 } },
    });
    renderHome(true, undefined, { client });
    await chooseGroup("Group tickets into lanes", "Owner");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Couldn’t load the lane counts.");
    const cell = await laneCell("pat@example.com");
    expect(
      await within(cell).findByRole("link", { name: /Fix the login redirect/ }),
    ).toBeInTheDocument();
    // The counts were retried automatically before the error showed.
    expect(recorded.filter(({ path }) => path.includes("/tickets/counts"))).toHaveLength(4);
    countsDown = false;
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    const pat = screen.getByRole("region", { name: "pat@example.com lane" });
    await waitFor(() =>
      expect(within(pat).getByRole("button", { name: /pat@example\.com/ })).toHaveTextContent(
        "pat@example.com1",
      ),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    // A later refresh whose counts fail keeps the lane's tickets.
    countsDown = true;
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT_ID) });
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load the lane counts.");
    expect(
      within(await laneCell("pat@example.com")).getByRole("link", {
        name: /Fix the login redirect/,
      }),
    ).toBeInTheDocument();
  });
});

describe("Factory board retained state", () => {
  it("keeps an own project instead of selecting a shared project with the same name", async () => {
    const recorded = serve({
      owned: false,
      level: LEVEL_READ,
      override: (_method, path) => {
        if (path === "/v1/sessions/projects")
          return [200, [{ id: "project-payments", name: "Payments" }]];
        if (path === "/v1/sessions")
          return [
            200,
            sessionRowsPage([wireListRow("owned-session", { project_id: "project-payments" })]),
          ];
        return undefined;
      },
    });
    renderHome(true);
    expect(await screen.findByTestId("sessions-board")).toBeInTheDocument();
    expect(factoryRequests(recorded)).toEqual(["/v1/projects/project-payments/factory"]);
    fireEvent.click(screen.getByRole("button", { name: "New session" }));
    expect(screen.getByTestId("project-floating-composer")).toBeInTheDocument();
  });

  it("collapses overflowing card labels, describes attention and keeps the popover independent", async () => {
    installResizableWidth(100);
    const viewer = "owner@example.com";
    identity.owner = viewer;
    const labels = [
      { key: "priority", value: "Check the redirect before the next release" },
      { key: "context", value: "" },
      { key: "assignee", value: "Builder" },
      { key: "approved", value: "" },
      { key: "needs-human", value: "Choose a release window" },
    ];
    const agent = {
      session_id: "linked",
      name: "Builder",
      identity_id: null,
      state: "idle",
      last_update: null,
      raised_ask: false,
      can_respond: false,
    };
    const card_status = {
      observed_at: Math.floor(Date.now() / 1000),
      wait: null,
      agents: [agent, { ...agent, session_id: "working", name: "Reviewer", state: "running" }],
      agents_total: 2,
      agents_total_capped: false,
    };
    serve({
      owned: true,
      level: LEVEL_EDIT,
      betaAvailable: true,
      override: (_method, path, _body, url) => {
        if (path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`)
          return [200, ticket({ labels })];
        if (path.endsWith("/read-state")) return [500, {}];
        if (path.endsWith("/tickets") && url.searchParams.get("stage_id") === "open")
          return [
            200,
            {
              data: [
                ticket({ labels, owner_id: "lee.park@example.com", card_status }),
                ticket({
                  id: NEW_TICKET_ID,
                  title: "Pick the phone layout",
                  labels: [{ key: "needs-human", value: "" }],
                  ask: { reason: "question", question: "Which layout?", responders: [viewer] },
                  card_status: { ...card_status, agents: [], agents_total: 0 },
                }),
              ],
              next_cursor: null,
            },
          ];
        return undefined;
      },
    });
    renderHome(true);
    const card = await screen.findByRole("link", { name: /Fix the login redirect/ });
    const mine = await screen.findByRole("link", { name: /Pick the phone layout/ });
    expect(card).toHaveAccessibleDescription(/1 comment/);
    expect(within(card.parentElement!).getByRole("button", { name: "+3 labels" })).toBeVisible();
    expect(card).toHaveAccessibleName("Fix the login redirect");
    expect(card).toHaveAccessibleDescription(/Owner: Lee Park/);
    expect(card).toHaveAccessibleDescription(/2 agents/);
    expect(card).toHaveAccessibleDescription(/Reviewer · working/);
    expect(mine).toHaveAccessibleDescription(/Question for you/);
    expect(card.parentElement!.querySelector(".lucide-tag")).toBeNull();
    expect(within(card.parentElement!).queryByRole("img", { name: /priority|context/ })).toBeNull();
    expect(
      within(card.parentElement!).queryByRole("img", { name: "assignee: Builder" }),
    ).toBeNull();
    expect(within(card.parentElement!).queryByRole("img", { name: "Approved" })).toBeNull();
    const labelsTrigger = within(card.parentElement!).getByRole("button", { name: "+3 labels" });
    fireEvent.mouseEnter(labelsTrigger);
    const labelsList = await screen.findByRole("dialog", { name: "Ticket labels" });
    expect(within(labelsList).getByText("assignee: Builder")).toBeVisible();
    expect(within(labelsList).getAllByRole("listitem")).toHaveLength(3);
    expect(
      within(labelsList).queryByText("priority: Check the redirect before the next release"),
    ).toBeNull();
    expect(within(labelsList).queryByText("needs-human: Choose a release window")).toBeNull();
    expect(within(card.parentElement!).getByTestId("factory-label-needs")).toHaveTextContent(
      "Needs a person",
    );
    expect(card).toHaveAccessibleDescription(/Choose a release window/);
    fireEvent.pointerDown(labelsList);
    fireEvent.mouseDown(labelsList);
    fireEvent.touchStart(labelsList);
    fireEvent.click(labelsList);
    expect(card).not.toHaveAttribute("aria-current", "true");
    fireEvent.keyDown(labelsList, { key: "Escape" });
    act(() => card.focus());
    await userEvent.setup().keyboard("{Enter}");
    expect(card).toHaveAttribute("aria-current", "true");
    const panel = await screen.findByTestId("factory-ticket-panel");
    expect(
      await within(panel).findByText("priority: Check the redirect before the next release"),
    ).toBeVisible();
    expect(within(panel).getByText("context", { exact: true })).toBeVisible();
    expect(within(panel).getByRole("button", { name: "Add or remove labels" })).toBeVisible();
    expect(card.parentElement).toHaveClass("bg-muted");
    expect(mine).not.toHaveAttribute("aria-current");
    expect(mine.parentElement).toHaveClass(
      "border-brand-accent/60!",
      "bg-brand-accent/5!",
      "ring-brand-accent/15",
    );
    const user = userEvent.setup();
    act(() => card.focus());
    await user.tab();
    expect(labelsTrigger).toHaveFocus();
    expect(screen.getByRole("dialog", { name: "Ticket labels" })).toBeVisible();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog", { name: "Ticket labels" })).toBeNull();
    expect(panel).toBeInTheDocument();
    expect(labelsTrigger).toHaveFocus();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("factory-ticket-panel")).toBeNull());
    fireEvent.click(mine);
    expect(mine).toHaveAttribute("aria-current", "true");
    expect(mine.parentElement).toHaveClass(
      "border-brand-accent/60!",
      "bg-brand-accent/5!",
      "ring-brand-accent/15",
    );
  });

  it("shows a ticket kind's name on its board card", async () => {
    const kind = { key: "kind", value: "kind-41c18e70" };
    serve({
      owned: true,
      level: LEVEL_EDIT,
      extraSettings: () => ({
        work_rules: { format: 3, approvals: [], kinds: [{ id: "kind-41c18e70", name: "SEV" }] },
      }),
      override: (_method, path, _body, url) => {
        if (path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`)
          return [200, ticket({ labels: [kind] })];
        if (path.endsWith("/tickets") && url.searchParams.get("stage_id") === "open")
          return [200, { data: [ticket({ labels: [kind] })], next_cursor: null }];
        return undefined;
      },
    });
    renderHome(true);
    const card = await screen.findByRole("link", { name: /Fix the login redirect/ });
    fireEvent.click(card);
    const panel = await screen.findByTestId("factory-ticket-panel");
    expect(await within(panel).findByText("kind: SEV")).toBeVisible();
    const chips = card.parentElement!.querySelector('[data-slot="ticket-card-label-rows"]')!;
    expect(chips.textContent).toBe("SEV");
    expect(card).toHaveAccessibleDescription(/Kind: SEV/);
    expect(card).not.toHaveAccessibleDescription(/kind-41c18e70/);
    fireEvent.pointerMove(chips.querySelector('[data-slot="tooltip-trigger"]')!, {
      pointerType: "mouse",
    });
    expect((await screen.findByRole("tooltip")).textContent).toBe("kind: SEV");
  });

  it("lists a card's other labels in its overflow popover beside the kind's name", async () => {
    installResizableWidth(100);
    const kind = { key: "kind", value: "kind-41c18e70" };
    const labels = [
      kind,
      { key: "priority", value: "Check the redirect before the next release" },
      { key: "context", value: "" },
    ];
    serve({
      owned: true,
      level: LEVEL_EDIT,
      extraSettings: () => ({
        work_rules: { format: 3, approvals: [], kinds: [{ id: "kind-41c18e70", name: "SEV" }] },
      }),
      override: (_method, path, _body, url) => {
        if (path.endsWith("/tickets") && url.searchParams.get("stage_id") === "open")
          return [200, { data: [ticket({ labels })], next_cursor: null }];
        return undefined;
      },
    });
    renderHome(true);
    const card = await screen.findByRole("link", { name: /Fix the login redirect/ });
    const labelRows = card.parentElement!.querySelector('[data-slot="ticket-card-label-rows"]')!;
    expect(labelRows.firstElementChild).toHaveTextContent("SEV");
    const labelsTrigger = within(card.parentElement!).getByRole("button", { name: "+2 labels" });
    fireEvent.mouseEnter(labelsTrigger);
    const labelsList = await screen.findByRole("dialog", { name: "Ticket labels" });
    const items = within(labelsList).getAllByRole("listitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "priority: Check the redirect before the next release",
      "context",
    ]);
    expect(card.parentElement).not.toHaveTextContent("kind-41c18e70");
  });

  it("keeps a ticket kind's id on its card when the work rules don't name it", async () => {
    serve({
      owned: true,
      level: LEVEL_EDIT,
      extraSettings: () => ({
        work_rules: { format: 3, approvals: [], kinds: [{ id: "kind-41c18e70", name: "SEV" }] },
      }),
      override: (_method, path, _body, url) => {
        if (path.endsWith("/tickets") && url.searchParams.get("stage_id") === "open")
          return [
            200,
            {
              data: [ticket({ labels: [{ key: "kind", value: "kind-retired" }] })],
              next_cursor: null,
            },
          ];
        return undefined;
      },
    });
    renderHome(true);
    const card = await screen.findByRole("link", { name: /Fix the login redirect/ });
    const chips = card.parentElement!.querySelector('[data-slot="ticket-card-label-rows"]')!;
    expect(chips.textContent).toBe("kind-retired");
    expect(card).toHaveAccessibleDescription(/Kind: kind-retired/);
  });

  it("truncates a long panel label and exposes its full text on keyboard focus", async () => {
    const label = { key: "context", value: "A long label value with details. ".repeat(12).trim() };
    // A card's chip, rendered inside the card's link, takes no focus and has no tooltip.
    const card = render(<TicketLabelChips labels={[label]} ask={null} viewerId={null} />);
    expect(card.container.querySelector('[data-slot="tooltip-trigger"]')).toBeNull();
    card.unmount();
    render(<TicketLabelChips labels={[label]} ask={null} viewerId={null} fullTextTooltips />);
    const text = screen.getByText(`${label.key}: ${label.value}`);
    expect(text).toHaveClass("min-w-0", "truncate");
    expect(text.closest('[data-slot="badge"]')).toHaveClass("max-w-full", "leading-none");
    const trigger = text.closest('[data-slot="tooltip-trigger"]')!;
    expect(trigger).toHaveClass("min-w-0", "max-w-full");
    await userEvent.setup().tab();
    expect(trigger).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(`${label.key}: ${label.value}`);
  });

  it("shows the approved sign-off as a green check chip with a plain tooltip", async () => {
    const approved = { key: "approved", value: "3b43db945c30db7ca5a70c28f6f883e00d226014" };
    const kind = { key: "kind", value: "ux" };
    const compact = render(
      <TicketLabelChips compact labels={[approved, kind]} ask={undefined} viewerId={null} />,
    );
    const chip = screen.getByRole("img", { name: "Approved at 3b43db9" });
    expect(chip).toHaveClass("bg-success/15", "text-success");
    expect(chip.querySelector("svg")).toHaveClass("lucide-circle-check");
    expect(screen.queryByRole("img", { name: "kind: ux" })).toBeNull();
    expect(compact.container.querySelector(".lucide-tag")).toBeNull();
    fireEvent.pointerMove(chip, { pointerType: "mouse" });
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Approved at 3b43db9");
    compact.unmount();
    render(<TicketLabelChips labels={[approved, kind]} ask={undefined} viewerId={null} />);
    const badge = screen.getByTestId("factory-label-approved");
    expect(badge).toHaveTextContent("Approved at 3b43db9");
    expect(badge).toHaveAttribute("title", `Approved at ${approved.value}`);
    expect(badge).toHaveClass("bg-success/15", "text-success");
    expect(badge.querySelector("svg")).toHaveClass("lucide-circle-check");
    expect(screen.getByText("kind: ux")).not.toHaveClass("text-success");
    expect(approvedText({ key: "approved", value: "" })).toBe("Approved");
    expect(approvedText({ key: "approved", value: "release 2" })).toBe("Approved: release 2");
  });

  it("keeps tooltip touch events separate from enclosing actions", async () => {
    function TouchAction() {
      const [touched, setTouched] = useState(false);
      return (
        <button type="button" aria-pressed={touched} onTouchStart={() => setTouched(true)}>
          <TicketLabelChips
            compact
            labels={[{ key: "approved", value: "" }]}
            ask={undefined}
            viewerId={null}
          />
        </button>
      );
    }
    render(<TouchAction />);
    const action = screen.getByRole("button");
    const label = screen.getByRole("img", { name: "Approved" });
    fireEvent.pointerMove(label, { pointerType: "mouse" });
    fireEvent.touchStart(await screen.findByRole("tooltip"));
    expect(action).toHaveAttribute("aria-pressed", "false");
    fireEvent.touchStart(label);
    expect(action).toHaveAttribute("aria-pressed", "true");
  });

  it.each([false, true])(
    "retries one lane page per click after repeated continuation failures (phone=%s)",
    async (phone) => {
      viewport.phone = phone;
      identity.owner = "owner@example.com";
      mockProjectFolderMenu();
      const approachEnd = observeLanePages();
      const replies: (() => void)[] = [];
      const recorded = serve({
        owned: true,
        level: LEVEL_MANAGE,
        override: (_method, path, _body, url) => {
          if (!path.endsWith("/tickets") || url.searchParams.get("stage_id") !== "open")
            return undefined;
          if (!url.searchParams.has("after"))
            return [200, { data: [ticket({ title: "First card" })], next_cursor: "retry-next" }];
          return new Promise((resolve) => {
            const attempt = replies.length;
            replies.push(() =>
              resolve(
                attempt < 2
                  ? [500, {}]
                  : [
                      200,
                      {
                        data: [ticket({ id: NEW_TICKET_ID, title: "Retried card" })],
                        next_cursor: null,
                      },
                    ],
              ),
            );
          });
        },
      });
      renderHome(true);
      const lane = await screen.findByTestId("factory-lane-open");
      const first = await within(lane).findByRole("link", { name: /First card/ });
      const scrollBox = first.closest(".overflow-y-auto") as HTMLElement;
      const pageRequests = () =>
        recorded.filter(({ path }) => path.includes("/tickets?") && path.includes("after="));
      expect(pageRequests()).toHaveLength(0);
      await approachEnd(scrollBox, false);
      await waitFor(() => expect(pageRequests()).toHaveLength(1));
      await act(async () => replies[0]());
      expect(await within(lane).findByRole("alert")).toHaveTextContent(
        "Couldn’t load more tickets.",
      );
      expect(pageRequests()).toHaveLength(1);

      fireEvent.click(within(lane).getByRole("button", { name: "Try again" }));
      await waitFor(() => expect(pageRequests()).toHaveLength(2));
      await act(async () => replies[1]());
      expect(await within(lane).findByRole("alert")).toHaveTextContent(
        "Couldn’t load more tickets.",
      );
      expect(pageRequests()).toHaveLength(2);

      fireEvent.click(within(lane).getByRole("button", { name: "Try again" }));
      await waitFor(() => expect(pageRequests()).toHaveLength(3));
      await act(async () => replies[2]());
      expect(await within(lane).findByRole("link", { name: /Retried card/ })).toBeVisible();
      await waitFor(() => expect(within(lane).queryByRole("alert")).toBeNull());
      expect(within(lane).queryByRole("status")).toBeNull();
      expect(pageRequests()).toHaveLength(3);
    },
  );

  it.each([false, true])(
    "automatically pages lane tickets and markers without draining pages, and retries errors (phone=%s)",
    async (phone) => {
      viewport.phone = phone;
      identity.owner = "owner@example.com";
      mockProjectFolderMenu();
      const approachEnd = observeLanePages();
      const resizeLane = observeLaneResizes();
      let nextPageUnavailable = true;
      let releasePage: (() => void) | undefined;
      let holdPage = true;
      let releaseManualPage: (() => void) | undefined;
      let releaseDragPage: (() => void) | undefined;
      let holdRefresh = false;
      let releaseRefresh: (() => void) | undefined;
      const recorded = serve({
        owned: true,
        level: LEVEL_MANAGE,
        extraSettings: () => ({
          ticket_filters: true,
          ticket_owner_handoffs: true,
          ticket_filter_groups: ["owner"],
          ticket_action_filters: { needs: ["you", "input"], unknown_counts: true },
        }),
        override: (_method, path, _body, url) => {
          if (url.searchParams.get("stage_id") !== "open") return undefined;
          const more = url.searchParams.has("after");
          const filtered = url.searchParams.has("needs");
          const last = ["lane-last", "filtered-last"].includes(url.searchParams.get("after") ?? "");
          const id = last ? "e".repeat(32) : more ? NEW_TICKET_ID : TICKET_ID;
          if (path.endsWith("/tickets") && more && nextPageUnavailable) {
            if (!holdPage) return [500, {}];
            holdPage = false;
            return new Promise((resolve) => {
              releasePage = () => resolve([500, {}]);
            });
          }
          if (path.endsWith("/tickets") && url.searchParams.get("after") === "lane-empty")
            return [200, { data: [], next_cursor: "lane-last" }];
          if (path.endsWith("/tickets")) {
            const reply: Reply = [
              200,
              {
                data: [
                  ticket({
                    id,
                    title: filtered
                      ? "Filtered card"
                      : last
                        ? "Last card"
                        : more
                          ? "Second card"
                          : "First card",
                  }),
                ],
                next_cursor: more
                  ? last
                    ? null
                    : filtered
                      ? "filtered-last"
                      : "lane-empty"
                  : filtered
                    ? "filtered-next"
                    : "lane-next",
              },
            ];
            if (!more && holdRefresh) {
              holdRefresh = false;
              return new Promise((resolve) => {
                releaseRefresh = () => resolve(reply);
              });
            }
            if (filtered && more && !last) {
              return new Promise((resolve) => {
                releaseDragPage = () => resolve(reply);
              });
            }
            if (last && !filtered) {
              return new Promise((resolve) => {
                releaseManualPage = () => resolve(reply);
              });
            }
            return reply;
          }
          if (path.endsWith("/read-state"))
            return [
              200,
              { data: [{ ticket_id: id, unread: more }], next_cursor: more ? null : "lane-next" },
            ];
          return undefined;
        },
      });
      const client = renderHome(true);
      const lane = await screen.findByTestId("factory-lane-open");
      const first = await within(lane).findByRole("link", { name: /First card/ });
      const scrollBox = first.closest(".overflow-y-auto") as HTMLElement;
      Object.defineProperties(scrollBox, {
        scrollHeight: {
          configurable: true,
          get: () =>
            within(lane)
              .queryByRole("button", { name: "Show more tickets" })
              ?.classList.contains("sr-only") === false
              ? 620
              : 590,
        },
        clientHeight: { configurable: true, value: 600 },
      });
      expect(first).not.toHaveAccessibleDescription(/Unread/);
      expect(within(lane).queryByRole("button", { name: "Load more" })).toBeNull();
      const pageRequests = () =>
        recorded.filter(({ path }) => path.includes("/tickets?") && path.includes("after="));
      expect(pageRequests()).toHaveLength(0);
      // An underfilled lane can reach another page without being able to scroll.
      await approachEnd(scrollBox, false);
      await waitFor(() => expect(releasePage).toBeDefined());
      expect(within(lane).getByRole("status")).toHaveTextContent("Loading more tickets");
      expect(within(lane).getByRole("link", { name: /First card/ })).toBe(first);
      await approachEnd(scrollBox);
      expect(pageRequests()).toHaveLength(1);
      await act(async () => releasePage!());
      expect(await within(lane).findByRole("alert")).toHaveTextContent(
        "Couldn’t load more tickets.",
      );
      const firstPageRequests = () =>
        recorded.filter(({ path }) => path.includes("/tickets?") && !path.includes("after="));
      const beforeRefresh = firstPageRequests().length;
      await act(async () => {
        await client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT_ID) });
      });
      expect(firstPageRequests().length).toBeGreaterThan(beforeRefresh);
      expect(within(lane).getByRole("button", { name: "Try again" })).toBeInTheDocument();
      expect(within(lane).queryByRole("status")).toBeNull();
      await approachEnd(scrollBox);
      await approachEnd(scrollBox, false);
      expect(pageRequests()).toHaveLength(1);
      nextPageUnavailable = false;
      holdRefresh = true;
      let refresh: Promise<void> | undefined;
      act(() => {
        refresh = client.invalidateQueries({ queryKey: factoryKeys.board(PROJECT_ID) });
      });
      await waitFor(() => expect(releaseRefresh).toBeDefined());
      fireEvent.click(within(lane).getByRole("button", { name: "Try again" }));
      expect(within(lane).getByRole("alert")).toHaveTextContent("Couldn’t load more tickets.");
      expect(pageRequests()).toHaveLength(1);
      await act(async () => {
        releaseRefresh!();
        await refresh;
      });
      expect(
        await within(lane).findByRole("link", { name: /Second card/ }),
      ).toHaveAccessibleDescription(/Unread/);
      expect(within(lane).getByRole("link", { name: /First card/ })).toBe(first);
      expect(
        recorded.filter(
          ({ path }) =>
            path === `/v1/projects/${PROJECT_ID}/tickets?stage_id=open&after=lane-next&limit=50`,
        ),
      ).toHaveLength(2);
      await approachEnd(scrollBox, false);
      expect(pageRequests()).toHaveLength(2);
      const pagingControl = within(lane).getByRole("button", { name: "Show more tickets" });
      expect(pagingControl).not.toHaveClass("sr-only");
      act(() => pagingControl.focus());
      Object.defineProperty(scrollBox, "scrollHeight", { configurable: true, value: 2000 });
      fireEvent.scroll(scrollBox, { target: { scrollTop: 1400 } });
      fireEvent.click(pagingControl);
      await waitFor(() => expect(pageRequests()).toHaveLength(3));
      await waitFor(() => expect(pagingControl).toHaveAttribute("aria-busy", "false"));
      expect(within(lane).queryByRole("link", { name: /Last card/ })).toBeNull();
      // At the physical bottom, downward input cannot increase the offset after an empty page.
      fireEvent.wheel(scrollBox, { deltaY: 100 });
      fireEvent.scroll(scrollBox, { target: { scrollTop: 1400 } });
      await approachEnd(scrollBox, false);
      expect(pageRequests()).toHaveLength(3);
      expect(pagingControl).not.toHaveClass("sr-only");
      fireEvent.click(pagingControl);
      await waitFor(() => expect(releaseManualPage).toBeDefined());
      expect(pagingControl).toHaveFocus();
      expect(pagingControl).toHaveAttribute("aria-disabled", "true");
      expect(pagingControl).toHaveAttribute("aria-busy", "true");
      fireEvent.click(pagingControl);
      expect(pageRequests()).toHaveLength(4);
      await act(async () => releaseManualPage!());
      await within(lane).findByRole("link", { name: /Last card/ });
      expect(pagingControl).toHaveFocus();
      expect(pagingControl).toHaveTextContent("All tickets shown");
      act(() => pagingControl.blur());
      expect(within(lane).queryByRole("button", { name: "All tickets shown" })).toBeNull();
      await approachEnd(scrollBox);
      expect(pageRequests()).toHaveLength(4);
      for (const resource of ["tickets", "read-state"])
        expect(recorded.map(({ path }) => path)).toContain(
          `/v1/projects/${PROJECT_ID}/${resource}?stage_id=open&after=lane-next&limit=50`,
        );
      fireEvent.click(screen.getByRole("link", { name: "Open filtered link" }));
      const filteredCard = await screen.findByRole("link", { name: /Filtered card/ });
      const filteredLane = screen.getByTestId("factory-lane-open");
      const filteredScroll = filteredCard.closest(".overflow-y-auto") as HTMLElement;
      Object.defineProperties(filteredScroll, {
        scrollHeight: { configurable: true, value: 3000 },
        clientHeight: { configurable: true, value: 600 },
      });
      fireEvent.scroll(filteredScroll, { target: { scrollTop: 0 } });
      expect(screen.queryByRole("link", { name: /Second card/ })).toBeNull();
      expect(pageRequests()).toHaveLength(4);
      fireEvent.pointerDown(filteredScroll);
      fireEvent.scroll(filteredScroll, { target: { scrollTop: 100 } });
      await approachEnd(filteredScroll, false);
      await waitFor(() => expect(releaseDragPage).toBeDefined());
      await act(async () => releaseDragPage!());
      await waitFor(() => expect(pageRequests()).toHaveLength(5));
      expect(pageRequests()[4].path).toContain("after=filtered-next");
      expect(pageRequests()[4].path).toContain("owner=sam%40example.test");
      await waitFor(() =>
        expect(within(filteredLane).getAllByRole("link", { name: /Filtered card/ })).toHaveLength(
          2,
        ),
      );
      expect(within(filteredLane).queryByRole("status")).toBeNull();
      expect(within(filteredLane).getByRole("button", { name: "Show more tickets" })).toHaveClass(
        "sr-only",
      );
      // The same scrollbar drag reaches the new bottom after a nonempty page arrives.
      await act(async () => {
        fireEvent.scroll(filteredScroll, { target: { scrollTop: 2300 } });
        fireEvent.scroll(filteredScroll, { target: { scrollTop: 2400 } });
        await new Promise<void>((resolve) => {
          requestAnimationFrame(() => resolve());
        });
      });
      const dragFallback = within(filteredLane).getByRole("button", { name: "Show more tickets" });
      expect(dragFallback).not.toHaveFocus();
      expect(dragFallback).not.toHaveClass("sr-only");
      await approachEnd(filteredScroll, false);
      expect(pageRequests()).toHaveLength(5);
      await act(async () => {
        fireEvent.scroll(filteredScroll, { target: { scrollTop: 0 } });
        await new Promise<void>((resolve) => {
          requestAnimationFrame(() => resolve());
        });
      });
      Object.defineProperty(filteredScroll, "scrollHeight", {
        configurable: true,
        get: () =>
          within(filteredLane)
            .getByRole("button", { name: "Show more tickets" })
            .classList.contains("sr-only")
            ? 590
            : 620,
      });
      await resizeLane(filteredScroll);
      const fallback = within(filteredLane).getByRole("button", { name: "Show more tickets" });
      expect(fallback).not.toHaveClass("sr-only");
      const fallbackVisibility: boolean[] = [];
      const visibilityObserver = new MutationObserver((records) => {
        for (const record of records) {
          fallbackVisibility.push(!record.oldValue?.split(" ").includes("sr-only"));
        }
      });
      visibilityObserver.observe(fallback, {
        attributes: true,
        attributeFilter: ["class"],
        attributeOldValue: true,
      });
      try {
        // Scrollbars alternate the content width without changing the lane's height.
        await resizeLane(filteredScroll, 305);
        await resizeLane(filteredScroll, 320);
        await resizeLane(filteredScroll, 305);
        await resizeLane(filteredScroll, 320);
        expect(fallback).not.toHaveClass("sr-only");
        expect(fallbackVisibility).not.toContain(false);
      } finally {
        visibilityObserver.disconnect();
      }
      expect(pageRequests()).toHaveLength(5);
      Object.defineProperties(filteredScroll, {
        scrollHeight: { configurable: true, value: 3000 },
        clientHeight: { configurable: true, value: 500 },
      });
      fireEvent.scroll(filteredScroll, { target: { scrollTop: 0 } });
      await resizeLane(filteredScroll);
      expect(within(filteredLane).getByRole("button", { name: "Show more tickets" })).toHaveClass(
        "sr-only",
      );
      // Scroll restoration can raise the offset repeatedly after a lane remounts.
      await act(async () => {
        fireEvent.scroll(filteredScroll, { target: { scrollTop: filteredScroll.scrollTop + 100 } });
      });
      await approachEnd(filteredScroll, false);
      await act(async () => {
        fireEvent.scroll(filteredScroll, { target: { scrollTop: filteredScroll.scrollTop + 100 } });
      });
      await approachEnd(filteredScroll, false);
      expect(pageRequests()).toHaveLength(5);
      await act(async () => {
        fireEvent.keyDown(filteredScroll, { key: "ArrowUp" });
        fireEvent.scroll(filteredScroll, { target: { scrollTop: filteredScroll.scrollTop - 100 } });
        fireEvent.scroll(filteredScroll, { target: { scrollTop: filteredScroll.scrollTop + 100 } });
      });
      await approachEnd(filteredScroll, false);
      expect(pageRequests()).toHaveLength(5);
      const inputTime = performance.now();
      const clock = vi.spyOn(performance, "now").mockReturnValue(inputTime);
      fireEvent.pointerDown(filteredScroll);
      clock.mockReturnValue(inputTime + 1001);
      await act(async () => {
        fireEvent.scroll(filteredScroll, { target: { scrollTop: filteredScroll.scrollTop + 100 } });
      });
      await approachEnd(filteredScroll, false);
      expect(pageRequests()).toHaveLength(5);
      clock.mockRestore();
      await act(async () => {
        fireEvent.keyDown(filteredScroll, { key: "PageDown" });
        fireEvent.scroll(filteredScroll, { target: { scrollTop: filteredScroll.scrollTop + 100 } });
      });
      await approachEnd(filteredScroll, false);
      await waitFor(() => expect(pageRequests()).toHaveLength(6));
      expect(pageRequests()[5].path).toContain("after=filtered-last");
      await waitFor(() =>
        expect(within(filteredLane).getAllByRole("link", { name: /Filtered card/ })).toHaveLength(
          3,
        ),
      );
    },
  );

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

  it("ignores stale session-panel state on the Factory board and contains the composer in its board", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true, `/projects/Payments?session=old-session&ticket=${TICKET_ID}`);
    const panel = await screen.findByTestId("factory-ticket-panel");
    act(() => useProjectComposerStore.getState().setOpen(true));
    const composer = screen.getByTestId("project-floating-composer");
    expect(composer.parentElement?.parentElement).toContainElement(
      screen.getByTestId("factory-ticket-board"),
    );
    expect(composer.parentElement?.parentElement).not.toContainElement(panel);
    const lane = screen.getByTestId("factory-lane-open");
    expect(lane.lastElementChild).toHaveStyle({ paddingBottom: "10rem" });
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.getByTestId("location")).toHaveTextContent("?session=old-session");
    expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
  });

  // Guards the unread boundary after the lanes leave for another board view, keeping their pages.
  const unreadViews = ["stage", "search", "Owner", "seen", "aborted"];
  const unreadJourneys = [
    ...unreadViews.map((view) => ({ view, action: "Escape" })),
    ...unreadViews.map((view) => ({ view, action: "Close panel" })),
    ...["stage", "search", "Owner"].map((view) => ({ view, action: "New ticket" })),
    { view: "viewer", action: "switch viewer" },
  ];
  it.each(unreadJourneys)(
    "checks the unread divider through $view navigation and $action",
    async ({ view, action }) => {
      identity.owner = "owner@example.com";
      let holdReadState = false;
      let releaseReadState: ((reply: Reply) => void) | undefined;
      serve({
        owned: true,
        level: LEVEL_EDIT,
        extraSettings: () => ({ ticket_filters: true, ticket_filter_groups: ["owner"] }),
        override: (method, path, _body, url) => {
          if (
            holdReadState &&
            path.endsWith("/read-state") &&
            url.searchParams.get("stage_id") === "open"
          ) {
            return new Promise<Reply>((resolve) => {
              releaseReadState = resolve;
            });
          }
          if (path.endsWith("/tickets/search"))
            return [
              200,
              {
                data: [{ ...ticket(), match: { field: "title", snippet: "" } }],
                next_cursor: null,
              },
            ];
          if (path.endsWith("/tickets/lanes"))
            return [
              200,
              {
                group: "owner",
                lanes: [{ value: "owner@example.com" }],
                has_more: false,
                next_cursor: null,
              },
            ];
          if (path.endsWith("/tickets/counts"))
            return [
              200,
              {
                group: "owner",
                lanes: [
                  {
                    value: "owner@example.com",
                    stages: [
                      { id: "open", count: 1, more: false },
                      { id: "done", count: 0, more: false },
                    ],
                  },
                ],
              },
            ];
          return path.endsWith("/read-state")
            ? [
                200,
                {
                  object: "list",
                  data: [
                    {
                      ticket_id: TICKET_ID,
                      last_position: 1,
                      seen_position: 0,
                      unread: true,
                    },
                  ],
                  next_cursor: null,
                },
              ]
            : serveLead(method, path);
        },
      });
      const client = renderHome(true, "/projects/Payments", { sideChat: true });
      expect(
        await screen.findByRole("link", { name: /Fix the login redirect/ }),
      ).toHaveAccessibleDescription(/Unread/);
      if (view === "aborted") {
        holdReadState = true;
        void client.invalidateQueries({
          queryKey: [...factoryKeys.boardView(PROJECT_ID, "owner@example.com", {}), "lane"],
        });
        await waitFor(() => expect(releaseReadState).toBeDefined());
      }
      if (["search", "seen", "aborted", "viewer"].includes(view)) {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        act(() => useProjectBoardSearchStore.getState().setQuery("login"));
        advanceTicketSearch();
        await screen.findByRole("region", { name: "Ticket search results" });
      } else if (view === "Owner") {
        fireEvent.keyDown(screen.getByRole("button", { name: "Group tickets into lanes" }), {
          key: "ArrowDown",
        });
        fireEvent.click(await screen.findByRole("menuitemradio", { name: "Owner" }));
        await screen.findByTestId("factory-ticket-groups");
      }
      if (view !== "stage") {
        await waitFor(() =>
          expect(
            client.getQueryCache().findAll({
              queryKey: [...factoryKeys.boardView(PROJECT_ID, "owner@example.com", {}), "lane"],
              type: "active",
            }),
          ).toHaveLength(0),
        );
      }
      if (view === "aborted") {
        // A canceled snapshot must not replace the pre-open boundary when it answers late.
        await act(async () =>
          releaseReadState!([
            200,
            {
              data: [{ ticket_id: TICKET_ID, last_position: 1, seen_position: 1, unread: false }],
              next_cursor: null,
            },
          ]),
        );
        releaseReadState = undefined;
      }
      if (view === "viewer") {
        act(() => {
          identity.owner = "other@example.test";
          for (const listener of identity.listeners) listener();
        });
        await waitFor(() =>
          expect(
            client.getQueryCache().findAll({
              queryKey: [...factoryKeys.boardView(PROJECT_ID, "other@example.test", {}), "search"],
            }).length,
          ).toBeGreaterThan(0),
        );
      }
      fireEvent.click(await screen.findByRole("link", { name: /Fix the login redirect/ }));
      const panel = await screen.findByTestId("factory-ticket-panel");
      if (view === "viewer") {
        await within(panel).findByText("Seen on staging too.");
        expect(within(panel).queryByTestId("factory-ticket-unread-divider")).toBeNull();
        return;
      }
      const initialDivider = await within(panel).findByTestId("factory-ticket-unread-divider");
      expect(initialDivider.nextElementSibling).toHaveAttribute("data-ticket-event-position", "1");
      await waitFor(() =>
        expect(
          screen.getByRole("link", { name: /Fix the login redirect/ }),
        ).not.toHaveAccessibleDescription(/Unread/),
      );
      fireEvent.change(await within(panel).findByRole("textbox", { name: "Comment" }), {
        target: { value: "Half-typed" },
      });
      fireEvent.click(screen.getByRole("link", { name: "Open ticket side chat" }));
      expect(await screen.findByTestId("project-session-panel")).toHaveTextContent("lead-1");
      expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}&chat=lead-1`);
      expect(panel).not.toBeVisible();
      if (action === "New ticket") {
        // Filing a ticket from an open chat opens the new ticket, not the old chat over it.
        fireEvent.click(screen.getByRole("button", { name: /New ticket/ }));
        fireEvent.change(screen.getByRole("textbox", { name: "Title" }), {
          target: { value: "Follow-up" },
        });
        fireEvent.click(screen.getByRole("button", { name: "Create ticket" }));
        await waitFor(() =>
          expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${NEW_TICKET_ID}`),
        );
        expect(screen.getByTestId("location")).not.toHaveTextContent("chat=");
        return;
      }
      if (action === "Escape") {
        // Escape closes the chat even from its composer, as the sessions board's panel does.
        fireEvent.keyDown(screen.getByRole("textbox", { name: "Message" }), { key: "Escape" });
        expect(screen.queryByTestId("project-session-panel")).toBeNull();
        expect(panel).toBeVisible();
        expect(within(panel).getByRole("textbox", { name: "Comment" })).toHaveValue("Half-typed");
        const restoredDivider = await within(panel).findByTestId("factory-ticket-unread-divider");
        expect(restoredDivider).not.toBe(initialDivider);
        expect(restoredDivider.nextElementSibling).toHaveAttribute(
          "data-ticket-event-position",
          "1",
        );
        await waitFor(() =>
          expect(within(panel).getByRole("link", { name: /^Lead/ })).toHaveFocus(),
        );
        return;
      }
      fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
      expect(panel).toBeVisible();
      expect(screen.getByTestId("location")).toHaveTextContent(`?ticket=${TICKET_ID}`);
      expect(screen.getByTestId("location")).not.toHaveTextContent("chat=");
      await waitFor(() => expect(within(panel).getByRole("link", { name: /^Lead/ })).toHaveFocus());
      if (view === "seen" || view === "aborted") {
        fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
        fireEvent.click(await screen.findByRole("link", { name: /Fix the login redirect/ }));
        const reopened = await screen.findByTestId("factory-ticket-panel");
        await within(reopened).findByText("Seen on staging too.");
        expect(within(reopened).queryByTestId("factory-ticket-unread-divider")).toBeNull();
      }
    },
  );

  it("focuses the ticket when the closed chat has no card to return to", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&chat=unlinked-1`);
    expect(await screen.findByTestId("project-session-panel")).toHaveTextContent("unlinked-1");
    fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
    await waitFor(() => expect(screen.getByTestId("factory-ticket-panel")).toHaveFocus());
  });

  it("doesn't read or mark a ticket's activity while a chat covers it", async () => {
    const ticketPath = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
    const originalFile = {
      id: "original-file",
      filename: "notes.txt",
      title: "Original attachment",
      description: "",
      kind: "artifact",
      content_type: "text/plain",
      bytes: 12,
      created_at: 0,
      ticket_id: TICKET_ID,
      folder: "",
      user_id: null,
      session_id: "lead-1",
      url: `/v1/projects/${PROJECT_ID}/files/original-file/content`,
    };
    const originalAttachment = {
      event_id: "original-output",
      position: 1,
      output: { type: "file", file_id: originalFile.id, title: originalFile.title },
      file: originalFile,
    };
    let attachmentsChanged = false;
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) => {
        if (path === `${ticketPath}/attachments`)
          return [
            200,
            {
              object: "list",
              next_cursor: null,
              data: attachmentsChanged
                ? [
                    { ...originalAttachment, file: null },
                    {
                      ...originalAttachment,
                      event_id: "new-output",
                      position: 2,
                      output: { type: "file", file_id: "added-file" },
                      file: {
                        ...originalFile,
                        id: "added-file",
                        title: "Added during chat",
                        url: `/v1/projects/${PROJECT_ID}/files/added-file/content`,
                      },
                    },
                  ]
                : [originalAttachment],
            },
          ];
        if (path === `${ticketPath}/pull-requests`) {
          const linked = [{ url: "https://github.com/example/repo/pull/7" }];
          return [200, { object: "list", data: linked, next_cursor: null }];
        }
        if (path === `${ticketPath}/pull-requests/status`)
          return [200, { object: "list", data: [] }];
        return undefined;
      },
    });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}&chat=lead-1`);
    expect(await screen.findByTestId("project-session-panel")).toHaveTextContent("lead-1");
    expect(await screen.findByTestId("factory-ticket-panel")).not.toBeVisible();
    // The hidden ticket has rendered, so its activity would have been read by now.
    expect(
      await within(screen.getByTestId("factory-ticket-panel")).findByText(
        "It loops after sign-in.",
      ),
    ).toBeInTheDocument();
    expect(
      await within(screen.getByTestId("factory-ticket-panel")).findByText("Original attachment"),
    ).toBeInTheDocument();
    const attachmentReads = () =>
      recorded.filter((request) => request.path.split("?")[0] === `${ticketPath}/attachments`)
        .length;
    const attachmentReadsUnderChat = attachmentReads();
    const activity = () =>
      recorded.filter(
        (request) => request.path.includes("/events") || request.path.endsWith("/seen"),
      );
    expect(activity()).toEqual([]);
    const ticketReads = () =>
      recorded.filter(
        (request) =>
          request.method === "GET" &&
          request.path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
      ).length;
    const pullRequestReads = () =>
      recorded.filter((request) => request.path.endsWith(`/${TICKET_ID}/pull-requests`)).length;
    const statusReads = () =>
      recorded.filter((request) => request.path.endsWith("/pull-requests/status")).length;
    const readsUnderChat = ticketReads();
    await waitFor(() => expect(pullRequestReads()).toBeGreaterThan(0));
    await waitFor(() => expect(statusReads()).toBeGreaterThan(0));
    const pullRequestReadsUnderChat = pullRequestReads();
    const statusReadsUnderChat = statusReads();
    attachmentsChanged = true;
    fireEvent.click(screen.getByRole("button", { name: "Close panel" }));
    await waitFor(() =>
      expect(recorded.some((request) => request.path.endsWith("/seen"))).toBe(true),
    );
    // Closing the chat reads the ticket again, as a removal during it wasn't watched, the
    // pull requests the chat's work may have linked, and what GitHub now shows of them.
    expect(ticketReads()).toBeGreaterThan(readsUnderChat);
    await waitFor(() => expect(pullRequestReads()).toBeGreaterThan(pullRequestReadsUnderChat));
    await waitFor(() => expect(statusReads()).toBeGreaterThan(statusReadsUnderChat));
    expect(await screen.findByRole("button", { name: /Added during chat/ })).toBeInTheDocument();
    expect(screen.getByText(/Original attachment — File no longer available/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Original attachment/ })).toBeNull();
    expect(attachmentReads()).toBeGreaterThan(attachmentReadsUnderChat);
  });

  it("keeps Escape inside a comment draft, and closes the panel when pressed outside text entry", async () => {
    serve({ owned: true, level: LEVEL_EDIT, override: serveLead });
    renderHome(true);
    const panel = await openTicketCard();
    const draft = await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.change(draft, { target: { value: "Keep this draft" } });
    fireEvent.keyDown(draft, { key: "Escape" });
    expect(draft).toHaveValue("Keep this draft");
    expect(screen.getByTestId("factory-ticket-panel")).toBe(panel);
    // Open role suggestions take the Escape themselves.
    fireEvent.change(draft, { target: { value: "Keep this draft for @le" } });
    const suggestions = await within(panel).findByRole("listbox", { name: "Roles to mention" });
    expect(suggestions).toBeVisible();
    expect(suggestions).toHaveClass("bottom-full");
    fireEvent.keyDown(draft, { key: "Escape" });
    expect(within(panel).queryByRole("listbox")).toBeNull();
    expect(draft).toHaveValue("Keep this draft for @le");
    expect(screen.getByTestId("factory-ticket-panel")).toBe(panel);
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByTestId("factory-ticket-panel")).toBeNull();
  });
});

/**
 * A project the caller manages whose board has *stages*, with *counts* tickets by stage and
 * the ticket listed in *ticketStage*. Opening the ticket reads *opened*, which stage moves
 * update; a move back to Open clears its finish, as the server does.
 */
function serveStages({
  stages,
  ticketStage,
  counts,
  opened = { stage_id: ticketStage },
  searchResults = [],
}: {
  stages: { id: string; name: string; is_complete: boolean; outcome: string | null }[];
  ticketStage: string;
  counts: Record<string, number>;
  opened?: Record<string, unknown>;
  searchResults?: unknown[];
}) {
  const project = `/v1/projects/${PROJECT_ID}`;
  const list = (data: unknown[]) => ({ object: "list", data, next_cursor: null });
  return serve({
    owned: true,
    level: LEVEL_MANAGE,
    override: (method, path, body, url) => {
      const stage = url.searchParams.get("stage_id");
      if (path === `${project}/factory`) {
        return [
          200,
          { mandate: "Ship the board.", stages: { stages }, permission_level: LEVEL_MANAGE },
        ];
      }
      if (path === `${project}/tickets/summary`) {
        const summary = stages.map(({ id }) => ({ id, count: counts[id] ?? 0, more: false }));
        return [200, { stages: summary }];
      }
      if (path === `${project}/tickets` && method === "GET") {
        return [200, list(stage === ticketStage ? [ticket({ stage_id: ticketStage })] : [])];
      }
      if (path === `${project}/read-state`) return [200, list([])];
      if (path === `${project}/tickets/search`) return [200, list(searchResults)];
      if (path === `${project}/tickets/${TICKET_ID}` && method === "PATCH") {
        const move = body as { stage_id?: string };
        Object.assign(opened, move, move.stage_id === "open" && { completed_at: null });
        return [200, ticket(opened)];
      }
      if (path === `${project}/tickets/${TICKET_ID}` && method === "GET") {
        return [200, ticket(opened)];
      }
      return undefined;
    },
  });
}

describe("Factory end stages", () => {
  // Merged and Cancelled end stages; the opened ticket is in Cancelled unless *opened* says otherwise.
  const serveEndStages = (opened: Record<string, unknown> = { stage_id: "cancelled" }) =>
    serveStages({
      stages: [
        { id: "open", name: "Open", is_complete: false, outcome: null },
        { id: "merged", name: "Merged", is_complete: true, outcome: "done" },
        { id: "cancelled", name: "Cancelled", is_complete: true, outcome: "cancelled" },
      ],
      ticketStage: "cancelled",
      counts: { open: 0, merged: 2, cancelled: 1 },
      opened,
    });

  it("folds several end stages into one Finished strip that opens and folds them together", async () => {
    const recorded = serveEndStages();
    renderHome(true);
    const strip = await screen.findByRole("button", { name: "Finished: 2 Merged, 1 Cancelled" });
    await waitFor(() => expect(strip).toHaveTextContent("3"));
    expect(screen.queryByRole("region", { name: "Merged" })).toBeNull();
    // Folded lanes read no tickets.
    const endLaneReads = () =>
      recorded.filter((request) => /stage_id=(merged|cancelled)/.test(request.path));
    expect(endLaneReads()).toEqual([]);

    fireEvent.click(strip);
    const cancelled = await screen.findByRole("region", { name: "Cancelled" });
    const card = await within(cancelled).findByRole("link", { name: /Fix the login redirect/ });
    expect(card).toHaveAttribute("data-cancelled");
    expect(card).toHaveAccessibleDescription(/Cancelled/);
    const merged = screen.getByRole("region", { name: "Merged" });
    // One control folds the group, and focus moves to it from the strip it replaced.
    const fold = within(merged).getByRole("button", { name: "Fold finished stages" });
    expect(screen.getAllByRole("button", { name: "Fold finished stages" })).toEqual([fold]);
    await waitFor(() => expect(fold).toHaveFocus());
    fireEvent.click(fold);
    expect(screen.queryByRole("region", { name: "Merged" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Cancelled" })).toBeNull();
    await waitFor(() => expect(screen.getByRole("button", { name: /^Finished:/ })).toHaveFocus());
  });

  it("replaces folded end lanes with the search results list", async () => {
    serveEndStages();
    renderHome(true);
    await screen.findByRole("button", { name: /^Finished:/ });
    act(() => useProjectBoardSearchStore.setState({ query: "login" }));
    expect(
      await screen.findByRole("region", { name: "Ticket search results" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Merged" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Cancelled" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Finished:/ })).toBeNull();
  });

  // The row follows completed_at, not the stage: an end-stage ticket can have no finish.
  it.each([
    { finish: "a recorded finish", hoursAgo: 3, shown: "3h" },
    {
      finish: "a null finish, as when filed straight into an end stage",
      hoursAgo: null,
      shown: null,
    },
    { finish: "no field, as from an older server", hoursAgo: undefined, shown: null },
  ])(
    "shows a cancelled ticket's Finished row only for a recorded finish: $finish",
    async ({ hoursAgo, shown }) => {
      const completed_at =
        typeof hoursAgo === "number" ? Math.floor(Date.now() / 1000) - hoursAgo * 3600 : hoursAgo;
      serveEndStages({ stage_id: "cancelled", completed_at });
      renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`);
      const panel = await screen.findByTestId("factory-ticket-panel");
      await within(panel).findByRole("combobox", { name: "Stage" });
      const finished = within(panel).queryByTestId("factory-ticket-finished");
      if (shown === null) {
        expect(finished).toBeNull();
      } else {
        expect(finished).toHaveTextContent(shown);
        expect(finished?.previousElementSibling).toHaveTextContent("Finished");
      }
    },
  );

  it("lists end stages under Finish as and reopens a cancelled ticket", async () => {
    const recorded = serveEndStages({
      stage_id: "cancelled",
      completed_at: Math.floor(Date.now() / 1000) - 3600,
    });
    renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`);
    const panel = await screen.findByTestId("factory-ticket-panel");
    const stage = await within(panel).findByRole("combobox", { name: "Stage" });
    fireEvent.keyDown(stage, { key: "ArrowDown" });
    const finish = await screen.findByRole("group", { name: "Finish as" });
    expect(
      within(finish)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Merged", "Cancelled"]);
    fireEvent.keyDown(await screen.findByRole("listbox"), { key: "Escape" });

    const reopen = within(panel).getByRole("button", { name: /Reopen/ });
    expect(reopen).toHaveAttribute("title", "Move back to Open");
    expect(within(panel).getByTestId("factory-ticket-finished")).toHaveTextContent("1h");
    fireEvent.click(reopen);
    await waitFor(() =>
      expect(recorded).toContainEqual({
        method: "PATCH",
        path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
        body: { stage_id: "open" },
      }),
    );
    // The refetched ticket has no finish, so the row goes.
    await waitFor(() => expect(within(panel).queryByTestId("factory-ticket-finished")).toBeNull());
  });
});

describe("Factory board controls", () => {
  afterEach(() => {
    viewport.phone = false;
    localStorage.clear();
  });

  /** Lays out the lanes side by side, so a drag can land on one, with *more* lanes' boxes. */
  function layOutLanes(more: Record<string, [number, number, number, number]> = {}) {
    const boxes: Record<string, [number, number, number, number]> = {
      "factory-lane-open": [0, 0, 200, 600],
      "factory-lane-done": [300, 0, 200, 600],
      "factory-ticket-card": [10, 60, 180, 60],
      ...more,
    };
    const labeled = Object.keys(boxes)
      .map((id) => `[data-testid="${id}"]`)
      .join(",");
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement,
    ) {
      // An element without a box of its own, such as the drag overlay, takes its content's.
      const own = this.dataset.testid ?? this.querySelector<HTMLElement>(labeled)?.dataset.testid;
      const [x, y, width, height] = boxes[own ?? ""] ?? [0, 0, 0, 0];
      return {
        x,
        y,
        left: x,
        top: y,
        width,
        height,
        right: x + width,
        bottom: y + height,
        toJSON: () => ({}),
      } as DOMRect;
    });
  }

  // Each step renders before the next, as a real drag does, so the drop target is known.
  async function dragCardToDone(card: HTMLElement) {
    await act(async () => {
      fireEvent.mouseDown(card, { button: 0, clientX: 20, clientY: 70 });
    });
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 30, clientY: 70 });
    });
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 340, clientY: 80 });
    });
    await act(async () => {
      fireEvent.mouseUp(document, { clientX: 340, clientY: 80 });
    });
    await dragSettled();
  }

  // dnd-kit swallows clicks for 50 ms after a drag ends; let that pass between tests.
  function dragSettled() {
    return act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 60);
      });
    });
  }

  it("lets an Editor drag a card to another stage, through the ticket's stage write", async () => {
    const recorded = serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true);
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    layOutLanes();
    // Time stands still through the drop, so the click that follows it comes at once.
    const droppedAt = Date.now();
    const clock = vi.spyOn(Date, "now").mockReturnValue(droppedAt);
    await dragCardToDone(card);
    await waitFor(() =>
      expect(recorded).toContainEqual({
        method: "PATCH",
        path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
        body: { stage_id: "done" },
      }),
    );
    const moved = () => screen.getAllByRole("link", { name: /Fix the login redirect/ })[0];
    // The click a drop ends with doesn't also open the card it moved; a later click does.
    fireEvent.click(moved());
    expect(screen.getByTestId("location")).not.toHaveTextContent("ticket=");
    clock.mockReturnValue(droppedAt + 1000);
    fireEvent.click(moved());
    expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);
  });

  it.each(["agents", "label chip"])(
    "drags a card from its %s, with no tooltip on the drag preview",
    async (start) => {
      const recorded = serve({
        owned: true,
        level: LEVEL_EDIT,
        betaAvailable: true,
        override: (method, path, _body, url) => {
          if (method !== "GET" || path !== `/v1/projects/${PROJECT_ID}/tickets`) return;
          const card_status = {
            observed_at: Math.floor(Date.now() / 1000),
            wait: null,
            agents: [
              {
                session_id: "builder",
                name: "Builder",
                identity_id: null,
                state: "idle",
                last_update: null,
                raised_ask: false,
                can_respond: false,
              },
            ],
            agents_total: 1,
            agents_total_capped: false,
          };
          const labeled = ticket({ card_status, labels: [{ key: "area", value: "accounts" }] });
          const open = url.searchParams.get("stage_id") === "open";
          return [200, { data: open ? [labeled] : [], next_cursor: null }];
        },
      });
      renderHome(true);
      const lane = await screen.findByRole("region", { name: "Open" });
      const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
      // The chip's or the stack's own overlay link, which forwards the card's drag handlers.
      const startOn = (link: HTMLElement) => {
        const root = link.closest<HTMLElement>('[data-slot="ticket-card"]')!;
        return start === "agents"
          ? within(root).getByTestId("factory-card-agents").parentElement!.querySelector("a")!
          : root.querySelector<HTMLElement>('[data-slot="ticket-card-label-rows"] a')!;
      };
      const target = startOn(card);
      // The drag starts with the start target's tooltip already open.
      await userEvent.setup().hover(target);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        start === "agents" ? "Agents (1): Builder" : "area: accounts",
      );
      layOutLanes();
      const droppedAt = Date.now();
      vi.spyOn(Date, "now").mockReturnValue(droppedAt);
      const triggersPerCard = () =>
        screen
          .getAllByTestId("factory-ticket-card")
          .map(
            (link) =>
              link
                .closest('[data-slot="ticket-card"]')!
                .querySelectorAll('[data-slot="tooltip-trigger"]').length,
          );
      await act(async () => {
        // A browser's press sends pointerdown before mousedown, which starts the drag.
        fireEvent.pointerDown(target, { button: 0, clientX: 20, clientY: 70 });
        fireEvent.mouseDown(target, { button: 0, clientX: 20, clientY: 70 });
      });
      await act(async () => {
        fireEvent.mouseMove(document, { clientX: 30, clientY: 70 });
      });
      // The press closes the open tooltip. The board card keeps its chip and agents
      // tooltips; the preview under the pointer has none.
      await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
      expect(triggersPerCard()).toEqual([2, 0]);
      await act(async () => {
        fireEvent.mouseMove(document, { clientX: 340, clientY: 80 });
      });
      await act(async () => {
        fireEvent.mouseUp(document, { clientX: 340, clientY: 80 });
      });
      await dragSettled();
      await waitFor(() =>
        expect(recorded).toContainEqual({
          method: "PATCH",
          path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
          body: { stage_id: "done" },
        }),
      );
      expect(screen.queryByRole("tooltip")).toBeNull();
      // The click a drop ends with doesn't open the card it moved.
      fireEvent.click(startOn(screen.getByRole("link", { name: /Fix the login redirect/ })));
      expect(screen.getByTestId("location")).not.toHaveTextContent("ticket=");
    },
  );

  it("doesn't let a Viewer drag cards", async () => {
    const recorded = serve({ owned: false, level: LEVEL_READ });
    renderHome(true);
    const lane = await screen.findByRole("region", { name: "Open" });
    const card = await within(lane).findByRole("link", { name: /Fix the login redirect/ });
    layOutLanes();
    await dragCardToDone(card);
    expect(recorded.some((request) => request.method === "PATCH")).toBe(false);
  });

  it("holds drags while a move is in flight, then shows its refusal or the moved card", async () => {
    const project = `/v1/projects/${PROJECT_ID}`;
    const list = (data: unknown[]) => ({ object: "list", data, next_cursor: null });
    let stageNow = "open";
    let refuse!: (reply: Reply) => void;
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path, body, url) => {
        if (path === `${project}/tickets` && method === "GET") {
          const stage = url.searchParams.get("stage_id");
          return [200, list(stage === stageNow ? [ticket({ stage_id: stageNow })] : [])];
        }
        if (path !== `${project}/tickets/${TICKET_ID}` || method !== "PATCH") return undefined;
        if (recorded.filter((request) => request.method === "PATCH").length === 1) {
          return new Promise<Reply>((resolve) => {
            refuse = resolve;
          });
        }
        stageNow = (body as { stage_id: string }).stage_id;
        return [200, ticket({ stage_id: stageNow })];
      },
    });
    const moves = () => recorded.filter((request) => request.method === "PATCH");
    renderHome(true);
    const open = await screen.findByRole("region", { name: "Open" });
    const card = await within(open).findByRole("link", { name: /Fix the login redirect/ });
    layOutLanes();
    await dragCardToDone(card);
    await waitFor(() => expect(moves()).toHaveLength(1));
    // A second drag waits for the first move's answer.
    await dragCardToDone(card);
    expect(moves()).toHaveLength(1);
    await act(async () => {
      refuse([403, { error: { code: "forbidden", message: "Not allowed to move it" } }]);
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn’t move Fix the login redirect: You can't do this: Not allowed to move it",
    );
    expect(within(open).getByRole("link", { name: /Fix the login redirect/ })).toBeInTheDocument();
    await dragCardToDone(within(open).getByRole("link", { name: /Fix the login redirect/ }));
    expect(moves()).toHaveLength(2);
    const done = screen.getByRole("region", { name: "Done" });
    await within(done).findByRole("link", { name: /Fix the login redirect/ });
    expect(within(open).queryByRole("link", { name: /Fix the login redirect/ })).toBeNull();
  });

  it("collapses a lane to a strip, remembers it for the project, and expands it again", async () => {
    serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true);
    const lane = await screen.findByRole("region", { name: "Open" });
    fireEvent.click(within(lane).getByRole("button", { name: "Collapse Open" }));
    const strip = screen.getByRole("region", { name: "Open" });
    expect(strip).toHaveAttribute("data-collapsed");
    // The strip's control still says how many tickets it holds.
    await waitFor(() =>
      expect(within(strip).getByRole("button", { name: "Expand Open, 1" })).toHaveFocus(),
    );
    expect(
      JSON.parse(localStorage.getItem(`omnigent.factoryBoard.collapsed.${PROJECT_ID}`) ?? "{}"),
    ).toEqual({ open: true });
    cleanup();
    const recorded = serve({ owned: true, level: LEVEL_EDIT });
    renderHome(true);
    const again = await screen.findByRole("region", { name: "Open" });
    expect(again).toHaveAttribute("data-collapsed");
    // A strip shows only the count, so it loads no cards until it opens.
    const laneReads = () =>
      recorded.filter((request) =>
        request.path.startsWith(`/v1/projects/${PROJECT_ID}/tickets?stage_id=open`),
      );
    expect(laneReads()).toEqual([]);
    fireEvent.click(within(again).getByRole("button", { name: /Expand Open/ }));
    const opened = screen.getByRole("region", { name: "Open" });
    expect(opened).not.toHaveAttribute("data-collapsed");
    await within(opened).findByRole("link", { name: /Fix the login redirect/ });
    expect(laneReads()).toHaveLength(1);
  });

  // Two active and two end stages, with the ticket in Open.
  const serveTwoEnds = (searchResults: unknown[] = []) =>
    serveStages({
      stages: [
        { id: "open", name: "Open", is_complete: false, outcome: null },
        { id: "working", name: "Working", is_complete: false, outcome: null },
        { id: "merged", name: "Merged", is_complete: true, outcome: "done" },
        { id: "dropped", name: "Dropped", is_complete: true, outcome: "cancelled" },
      ],
      ticketStage: "open",
      counts: { open: 1 },
      searchResults,
    });

  /** Simulate an 800px board, narrower than four lanes at their minimum widths. */
  function narrowBoard() {
    return vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this.dataset.testid === "factory-ticket-board" ? 800 : 0;
    });
  }

  it("keeps every lane open when Finished opens on an 800px board, scrolling the lane row", async () => {
    serveTwoEnds();
    narrowBoard();
    renderHome(true);
    fireEvent.click(await screen.findByRole("button", { name: /^Finished/ }));
    const board = screen.getByTestId("factory-ticket-board");
    expect(board.clientWidth).toBe(800);
    expect(board).toHaveClass("overflow-x-auto");
    const laneNames = ["Open", "Working", "Merged", "Dropped"];
    const expectOpen = (name: string) => {
      const lane = within(board).getByRole("region", { name });
      expect(lane).not.toHaveAttribute("data-collapsed");
      expect(lane).toHaveClass("min-w-52");
      expect(lane.parentElement).toBe(board);
    };
    laneNames.forEach(expectOpen);
    const foldControl = within(screen.getByRole("region", { name: "Merged" })).getByRole("button", {
      name: "Fold finished stages",
    });
    await waitFor(() => expect(foldControl).toHaveFocus());

    fireEvent.click(screen.getByRole("button", { name: "Collapse Working" }));
    expect(screen.getByRole("region", { name: "Working" })).toHaveAttribute("data-collapsed");
    ["Open", "Merged", "Dropped"].forEach(expectOpen);
    fireEvent.click(screen.getByRole("button", { name: /Expand Working/ }));
    laneNames.forEach(expectOpen);

    fireEvent.click(foldControl);
    expect(await screen.findByRole("button", { name: /^Finished/ })).toHaveFocus();
    expect(screen.queryByRole("region", { name: "Merged" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Dropped" })).toBeNull();
    ["Open", "Working"].forEach(expectOpen);
  });

  it("keeps active lanes open when a drag reveals end strips that take the drop", async () => {
    const recorded = serveTwoEnds();
    renderHome(true);
    const card = await within(await screen.findByRole("region", { name: "Open" })).findByRole(
      "link",
      { name: /Fix the login redirect/ },
    );
    layOutLanes({ "factory-lane-merged": [600, 0, 40, 600] });
    await act(async () => {
      fireEvent.mouseDown(card, { button: 0, clientX: 20, clientY: 70 });
    });
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 30, clientY: 70 });
    });
    // The drag shows Merged and Dropped as strips, which take drops; Working stays open.
    expect(await screen.findByRole("region", { name: "Merged" })).toHaveAttribute("data-collapsed");
    expect(screen.getByRole("region", { name: "Dropped" })).toHaveAttribute("data-collapsed");
    expect(screen.getByRole("region", { name: "Working" })).not.toHaveAttribute("data-collapsed");
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 620, clientY: 80 });
    });
    await act(async () => {
      fireEvent.mouseUp(document, { clientX: 620, clientY: 80 });
    });
    await dragSettled();
    // The strip the drag revealed takes the card.
    await waitFor(() =>
      expect(recorded).toContainEqual({
        method: "PATCH",
        path: `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`,
        body: { stage_id: "merged" },
      }),
    );
    // The drag showed the end lanes only while it lasted: Finished folds back as it was.
    expect(await screen.findByTestId("factory-lane-finished")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Merged" })).toBeNull();
  });

  it("keeps the fold control on a first end lane someone collapsed", async () => {
    localStorage.setItem(
      `omnigent.factoryBoard.collapsed.${PROJECT_ID}`,
      JSON.stringify({ merged: true }),
    );
    serveTwoEnds();
    renderHome(true);
    fireEvent.click(await screen.findByRole("button", { name: /^Finished/ }));
    const merged = await screen.findByRole("region", { name: "Merged" });
    expect(merged).toHaveAttribute("data-collapsed");
    fireEvent.click(within(merged).getByRole("button", { name: "Fold finished stages" }));
    expect(await screen.findByRole("button", { name: /^Finished/ })).toHaveFocus();
  });

  it("cleans up a drag when search replaces the board and restores lane controls", async () => {
    const recorded = serveTwoEnds([
      { ...ticket(), match: { field: "title", snippet: "Fix the login redirect" } },
    ]);
    renderHome(true, "/projects/Payments");
    const open = await screen.findByRole("region", { name: "Open" });
    const card = await within(open).findByRole("link", { name: /Fix the login redirect/ });
    expect(await screen.findByRole("button", { name: /^Finished:/ })).toBeInTheDocument();
    layOutLanes({ "factory-lane-working": [300, 0, 200, 600] });
    await act(async () => {
      fireEvent.mouseDown(card, { button: 0, clientX: 20, clientY: 70 });
      fireEvent.mouseMove(document, { clientX: 30, clientY: 70 });
    });
    expect(card.parentElement).toHaveClass("opacity-40");
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 340, clientY: 80 });
    });
    expect(screen.getByRole("region", { name: "Working" })).toHaveClass("ring-2");

    act(() => useProjectBoardSearchStore.getState().setQuery("login"));
    expect(
      await screen.findByRole("region", { name: "Ticket search results" }),
    ).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole("button", { name: "Collapse Open" })).toBeNull());
    await dragSettled();
    fireEvent.click(screen.getByRole("link", { name: /Fix the login redirect/ }));
    expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);

    await act(async () => {
      fireEvent.mouseUp(document, { clientX: 340, clientY: 80 });
    });

    act(() => useProjectBoardSearchStore.getState().setQuery(""));
    const returned = await within(await screen.findByRole("region", { name: "Open" })).findByRole(
      "link",
      { name: /Fix the login redirect/ },
    );
    expect(returned.parentElement).not.toHaveClass("opacity-40");
    expect(screen.getAllByRole("link", { name: /Fix the login redirect/ })).toEqual([returned]);
    expect(screen.getByRole("button", { name: "Collapse Open" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Finished:/ })).toBeInTheDocument();
    expect(recorded.some((request) => request.method === "PATCH")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Collapse Open" }));
    expect(screen.getByRole("region", { name: "Open" })).toHaveAttribute("data-collapsed");
  });

  it("cancels a pending drag and leaves search results non-draggable", async () => {
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path) =>
        path.endsWith("/tickets/search")
          ? [
              200,
              {
                data: [
                  { ...ticket(), match: { field: "title", snippet: "Fix the login redirect" } },
                ],
                next_cursor: null,
              },
            ]
          : undefined,
    });
    renderHome(true, "/projects/Payments");
    const open = await screen.findByRole("region", { name: "Open" });
    const card = await within(open).findByRole("link", { name: /Fix the login redirect/ });
    layOutLanes();
    await act(async () => {
      fireEvent.mouseDown(card, { button: 0, clientX: 20, clientY: 70 });
    });

    act(() => useProjectBoardSearchStore.getState().setQuery("login"));
    expect(
      await screen.findByRole("region", { name: "Ticket search results" }),
    ).toBeInTheDocument();
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 30, clientY: 70 });
    });
    await dragSettled();
    const result = screen.getByRole("link", { name: /Fix the login redirect/ });
    fireEvent.click(result);
    expect(screen.getByTestId("location")).toHaveTextContent(`ticket=${TICKET_ID}`);
    expect(recorded.some((request) => request.method === "PATCH")).toBe(false);
    await act(async () => {
      fireEvent.mouseUp(document, { clientX: 30, clientY: 70 });
    });

    // The same gesture that drags a board card must not turn a result into a drag source.
    await act(async () => {
      fireEvent.mouseDown(result, { button: 0, clientX: 20, clientY: 70 });
    });
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 30, clientY: 70 });
    });
    expect(result.parentElement).not.toHaveClass("opacity-40");
    expect(screen.getAllByRole("link", { name: /Fix the login redirect/ })).toEqual([result]);
    await act(async () => {
      fireEvent.mouseMove(document, { clientX: 340, clientY: 80 });
    });
    await act(async () => {
      fireEvent.mouseUp(document, { clientX: 340, clientY: 80 });
    });
    await dragSettled();
    expect(recorded.some((request) => request.method === "PATCH")).toBe(false);
  });

  it("shows one stage at a time on phones, from tabs that remember the last one", async () => {
    viewport.phone = true;
    // The phone header shows the project's menu, whose actions come from the sidebar.
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {
        openRename: () => undefined,
        openSettings: () => undefined,
        openDelete: () => undefined,
        onMenuOpen: () => undefined,
        onMenuClose: () => undefined,
        onCloseAutoFocus: () => undefined,
      },
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (_method, path, _body, url) =>
        path.endsWith("/tickets") && url.searchParams.get("stage_id") === "open"
          ? [
              200,
              {
                data: [ticket({ labels: [{ key: "priority", value: "Before release" }] })],
                next_cursor: null,
              },
            ]
          : undefined,
    });
    renderHome(true);
    const card = await screen.findByRole("link", { name: /Fix the login redirect/ });
    const labels = card.parentElement!.querySelector<HTMLElement>(
      '[data-slot="ticket-card-label-rows"]',
    )!;
    expect(within(labels).getByText("priority: Before release")).toBeVisible();
    expect(within(labels).queryByRole("button", { name: /labels/ })).toBeNull();
    expect(within(card.parentElement!).queryByRole("img")).toBeNull();
    expect(
      within(screen.getByRole("tablist", { name: "Lanes" }))
        .getAllByRole("tab")
        .map((tab) => tab.textContent),
    ).toEqual(["Open1", "Done"]);
    fireEvent.mouseDown(screen.getByRole("tab", { name: /Done/ }));
    expect(await screen.findByText("Nothing in Done right now.")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Fix the login redirect/ })).toBeNull();
    cleanup();
    serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) =>
        method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets`
          ? [200, { object: "list", data: [], next_cursor: null }]
          : undefined,
    });
    renderHome(true);
    expect(await screen.findByRole("tab", { selected: true })).toHaveTextContent("Done");
    fireEvent.mouseDown(screen.getByRole("tab", { name: /Open/ }));
    const openPanel = await screen.findByRole("tabpanel");
    expect(await within(openPanel).findByText("Nothing new right now.")).toBeVisible();
    fireEvent.click(within(openPanel).getByRole("button", { name: "New ticket" }));
    expect(await screen.findByRole("region", { name: "New ticket" })).toBeVisible();
  });

  it("keeps the phone first-lane action from Viewers", async () => {
    viewport.phone = true;
    localStorage.removeItem(`omnigent.factoryBoard.phoneLane.${PROJECT_ID}`);
    vi.mocked(useProjectFolderMenu).mockReturnValue({
      actions: {
        openRename: () => undefined,
        openSettings: () => undefined,
        openDelete: () => undefined,
        onMenuOpen: () => undefined,
        onMenuClose: () => undefined,
        onCloseAutoFocus: () => undefined,
      },
      dialogs: null,
    } as unknown as ReturnType<typeof useProjectFolderMenu>);
    serve({
      owned: false,
      level: LEVEL_READ,
      override: (method, path) =>
        method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets`
          ? [200, { object: "list", data: [], next_cursor: null }]
          : undefined,
    });
    renderHome(false, undefined, { factoryAvailable: true });
    const openPanel = await screen.findByRole("tabpanel");
    expect(await within(openPanel).findByText("Nothing new right now.")).toBeVisible();
    expect(within(openPanel).queryByRole("button", { name: "New ticket" })).toBeNull();
  });
});

describe("Pinned final result", () => {
  const retryFingerprint = "retry-settings";

  function renderRetryError(retryAfter: string) {
    const path = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}/final-result`;
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, url) =>
        method === "GET" && url === path
          ? [
              503,
              { error: { code: "storage_unavailable", message: "Try later" } },
              { "Retry-After": retryAfter },
            ]
          : undefined,
    });
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <FactoryTicketFinalResult
          projectId={PROJECT_ID}
          ticket={{ id: TICKET_ID, stage_id: "done", last_position: 1 }}
          fingerprint={retryFingerprint}
          active
          updating={false}
          fallbackSessionId={null}
        />
      </QueryClientProvider>,
    );
    return { client, recorded };
  }

  it("keeps retry disabled after an early wake and enables it at the deadline", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { client, recorded } = renderRetryError("1");
    const retry = await screen.findByRole("button", { name: "Try final update again" });
    const now = Date.now();
    const query = client
      .getQueryCache()
      .findAll({ predicate: (entry) => entry.state.status === "error" })[0]!;
    const remaining = query.state.errorUpdatedAt + 1000 - now;
    // Moving the wall clock back lets the existing timer wake before its deadline.
    vi.setSystemTime(now - 2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(remaining);
    });
    expect(retry).toBeDisabled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5);
    });
    expect(retry).toBeEnabled();
    const reads = recorded.length;
    fireEvent.click(retry);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(recorded).toHaveLength(reads + 1);
    expect(retry).toBeDisabled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_100);
    });
    expect(retry).toBeEnabled();
    expect(vi.getTimerCount()).toBeLessThanOrEqual(1);
    client.clear();
  });

  it("keeps a long retry window through a backward clock jump", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { client } = renderRetryError("4000000");
    const retry = await screen.findByRole("button", { name: "Try final update again" });
    expect(retry).toBeDisabled();
    vi.setSystemTime(Date.now() - 40 * 24 * 60 * 60 * 1000);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_100);
    });
    expect(retry).toBeDisabled();
    expect(vi.getTimerCount()).toBeLessThanOrEqual(2);
    vi.setSystemTime(Date.now() + 40 * 24 * 60 * 60 * 1000);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_147_483_647);
    });
    expect(retry).toBeEnabled();
    client.clear();
  });

  // Guards stale authorized text, lifecycle races and draft preservation through real query hooks.
  const finalResultChanges = [
    "settings and activity",
    "retry and missing results",
    "ticket-reopen",
    "stage-reclassification",
    "author-context",
  ];
  it.each(finalResultChanges)(
    "keeps the ask and draft through final-result changes (%s)",
    async (change) => {
      const path = `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`;
      const fileId = "11111111222222223333333344444444";
      const contentUrl = `/v1/projects/${PROJECT_ID}/files/${fileId}/content`;
      const withMedia = change === "stage-reclassification";
      if (withMedia) {
        vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:pinned-media");
        vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
      }
      const key = factoryKeys.ticket(PROJECT_ID, TICKET_ID);
      const resultKey = [...key, "final-result"];
      let current = ticket({
        stage_id: "done",
        ask: {
          reason: "question",
          question: "Choose a release window.",
          responders: [],
        },
      });
      let doneComplete = true;
      let reviewComplete = false;
      const fingerprint = () => `settings-${doneComplete}-${reviewComplete}`;
      let authorStatus = 200;
      let reportsFingerprint = true;
      const stages = () => [
        { id: "open", name: "Open", is_complete: false },
        { id: "review", name: "Review", is_complete: reviewComplete },
        { id: "done", name: "Done", is_complete: doneComplete },
        { id: "archived", name: "Archived", is_complete: true },
      ];
      let mode = "present";
      let activity = events;
      let denied = false;
      let metadataFailed = false;
      let release: ((reply: Reply) => void) | undefined;
      const present = () => ({
        stage_id: current.stage_id,
        last_position: current.last_position,
        stage_settings_fingerprint: fingerprint(),
        state: "present",
        result: {
          event_id: "final-1",
          position: 1,
          text:
            "The **login fix** is ready to use. [Implementation](/workspace/login.py)" +
            (withMedia ? `\n\n![Pinned clip](${contentUrl})` : ""),
          user_id: "owner@example.com",
          session_id: "author-session",
          created_at: 1_700_000_100,
        },
      });
      const recorded = serve({
        owned: true,
        level: LEVEL_EDIT,
        extraSettings: () => ({
          stages: { stages: stages() },
          stage_settings_fingerprint: reportsFingerprint ? fingerprint() : undefined,
        }),
        override: (method, url, body) => {
          if (change === "author-context") {
            const role = serveLead(method, url);
            if (role) return role;
            if (url === "/v1/sessions/author-session" || url === "/v1/sessions/lead-1")
              return [
                url.endsWith("author-session") ? authorStatus : 200,
                {
                  id: url.split("/").at(-1),
                  created_at: 1,
                  permission_level: LEVEL_READ,
                },
              ];
            if (url.includes("/resources/environments/") && url.includes("/filesystem"))
              return [
                200,
                {
                  object: "list",
                  base: "/workspace",
                  has_more: false,
                  data: [{ id: "login.py", name: "login.py", path: "login.py", type: "file" }],
                },
              ];
            if (url.includes("/resources/environments/"))
              return [200, { metadata: { root: "/workspace", home: "/home/demo" } }];
          }
          if (url === `/v1/projects/${PROJECT_ID}/files/${fileId}`)
            return [
              200,
              {
                id: fileId,
                filename: "clip.mp4",
                url: contentUrl,
                content_type: "video/mp4",
                bytes: 4,
              },
            ];
          if (url === contentUrl)
            return [200, new Response("clip", { headers: { "Content-Type": "video/mp4" } })];
          if (url === path) {
            if (metadataFailed && method === "GET")
              return [503, { error: { code: "storage_unavailable", message: "Try later" } }];
            if (denied) return [403, { error: { code: "forbidden", message: "Access refused" } }];
            if (method === "PATCH")
              current = {
                ...current,
                ...(body as object),
                last_position: current.last_position + 1,
              };
            return [200, current];
          }
          if (url === `${path}/events`) return [200, { data: activity, next_cursor: null }];
          if (url === `${path}/final-result`) {
            if (mode === "ahead") {
              metadataFailed = true;
              return [200, { ...present(), last_position: current.last_position + 1 }];
            }
            if (mode === "held")
              return new Promise<Reply>((resolve) => {
                release = resolve;
              });
            if (mode === "refused") {
              denied = true;
              return [403, { error: { code: "forbidden", message: "Access refused" } }];
            }
            if (mode === "unsupported") return [404, { detail: "Not Found" }];
            if (mode === "outage")
              return [
                503,
                { error: { code: "storage_unavailable", message: "Try later" } },
                { "Retry-After": "1" },
              ];
            return [
              200,
              mode === "present"
                ? present()
                : {
                    stage_id: current.stage_id,
                    last_position: current.last_position,
                    stage_settings_fingerprint: fingerprint(),
                    state: mode,
                    result: null,
                  },
            ];
          }
          return undefined;
        },
      });
      const client = renderHome(true, `/projects/Payments?ticket=${TICKET_ID}`);
      const panel = await screen.findByTestId("factory-ticket-panel");
      const pin = await within(panel).findByRole("region", { name: "Final update" });
      await within(pin).findByText("is ready to use.", { exact: false });
      expect(pin).toHaveTextContent("The login fix is ready to use.");
      if (withMedia) {
        const video = await within(pin).findByLabelText("Pinned clip", { selector: "video" });
        expect(video).toHaveAttribute("src", "blob:pinned-media");
        expect(video).toHaveAttribute("controls");
      }
      if (change === "ticket-reopen") {
        expect(pin.querySelector("time")).toHaveAttribute("datetime", "2023-11-14T22:15:00.000Z");
        expect(pin.querySelector("time")).toHaveTextContent("2023");
      }
      expect(within(panel).getByText(/Choose a release window/)).toBeInTheDocument();
      if (change === "author-context") {
        await waitFor(() =>
          expect(client.getQueryData(["conversation-backfill", "author-session"])).toMatchObject({
            id: "author-session",
          }),
        );
        fireEvent.click(await within(pin).findByRole("button", { name: "Implementation" }));
        await waitFor(() =>
          expect(screen.getByTestId("location")).toHaveTextContent(
            "/c/author-session?file=login.py",
          ),
        );
        fireEvent.click(screen.getByRole("button", { name: "Back once" }));
        const returned = await screen.findByRole("region", { name: "Final update" });
        authorStatus = 404;
        await act(async () => {
          await client.invalidateQueries({
            queryKey: ["conversation-backfill", "author-session"],
          });
        });
        await waitFor(() =>
          expect(client.getQueryData(["conversation-backfill", "author-session"])).toBe(null),
        );
        fireEvent.click(await within(returned).findByRole("button", { name: "Implementation" }));
        await waitFor(() =>
          expect(screen.getByTestId("location")).toHaveTextContent("/c/lead-1?file=login.py"),
        );
        return;
      }
      fireEvent.click(within(panel).getByRole("button", { name: "Edit description" }));
      const description = within(panel).getByRole("textbox", { name: "Description" });
      fireEvent.change(description, { target: { value: "Unsaved description" } });
      const comment = within(panel).getByRole("textbox", { name: "Comment" });
      fireEvent.change(comment, { target: { value: "Keep my unsent reply" } });
      comment.focus();
      async function refresh() {
        await act(async () => {
          await client.invalidateQueries({ queryKey: resultKey });
        });
      }
      if (change === "settings and activity") {
        // Another client changed settings while our shared settings query was still fresh.
        reviewComplete = true;
        await refresh();
        await within(panel).findByText("Final update unavailable. Check ticket activity.");
        fireEvent.click(within(panel).getByRole("button", { name: "Try final update again" }));
        await within(panel).findByText("is ready to use.", { exact: false });
        expect(description).toHaveValue("Unsaved description");
        expect(comment).toHaveValue("Keep my unsent reply");

        current = { ...current, last_position: 2 };
        activity = [
          ...events,
          {
            ...events[1],
            id: "event-2",
            position: 2,
            payload: {
              text: "A newer ordinary comment",
              audience: "human",
            },
          },
        ];
        await act(async () => {
          await client.invalidateQueries({ queryKey: [...key, "events"] });
        });
        await waitFor(() =>
          expect(client.getQueryData<{ last_position: number }>(key)?.last_position).toBe(2),
        );
        await within(panel).findByText("is ready to use.", { exact: false });
        mode = "ahead";
        await refresh();
        await waitFor(() => expect(client.getQueryState(key)?.status).toBe("error"));
        await within(panel).findByText("Final update unavailable. Check ticket activity.");
        metadataFailed = false;
        current = { ...current, last_position: current.last_position + 1 };
        mode = "present";
        fireEvent.click(within(panel).getByRole("button", { name: "Try final update again" }));
        await waitFor(() =>
          expect(client.getQueryData<{ last_position: number }>(key)?.last_position).toBe(3),
        );
        await within(panel).findByText("is ready to use.", { exact: false });
        mode = "unavailable";
        await refresh();
        expect(
          await within(panel).findByText("Final update unavailable. Check ticket activity."),
        ).toBeInTheDocument();
        expect(comment).toHaveValue("Keep my unsent reply");
        expect(comment).toHaveFocus();
        mode = "present";
        fireEvent.click(within(panel).getByRole("button", { name: "Try final update again" }));
        await within(panel).findByText("is ready to use.", { exact: false });
        return;
      }
      if (change === "retry and missing results") {
        vi.useFakeTimers({ shouldAdvanceTime: true });
        mode = "outage";
        await refresh();
        expect(
          await within(panel).findByText("Final update temporarily unavailable. Try again."),
        ).toBeInTheDocument();
        const retry = within(panel).getByRole("button", { name: "Try final update again" });
        expect(retry).toBeDisabled();
        await act(async () => {
          await vi.advanceTimersByTimeAsync(1000);
        });
        await waitFor(() => expect(retry).toBeEnabled(), { timeout: 2500 });
        mode = "present";
        fireEvent.click(retry);
        await within(panel).findByText("is ready to use.", { exact: false });
        mode = "absent";
        await refresh();
        await within(panel).findByText("No final update has been posted for this completion.");
        mode = "unsupported";
        await refresh();
        await waitFor(() =>
          expect(within(panel).queryByRole("region", { name: "Final update" })).toBeNull(),
        );
        return;
      }
      if (change === "stage-reclassification") {
        mode = "held";
        await act(async () => {
          void client.invalidateQueries({ queryKey: resultKey });
        });
        await waitFor(() => expect(release).toBeTypeOf("function"));
        const oldAnswer = present();
        const releaseOld = release!;
        // This change keeps the ticket completed and its coordinates identical.
        reviewComplete = true;
        await act(async () => {
          await client.invalidateQueries({
            queryKey: factoryKeys.settings(PROJECT_ID),
            exact: true,
          });
        });
        await waitFor(() => expect(release).not.toBe(releaseOld));
        await act(async () => {
          releaseOld([200, oldAnswer]);
          release!([200, oldAnswer]);
        });
        await within(panel).findByText("Final update unavailable. Check ticket activity.");
        expect(within(panel).queryByText("is ready to use.", { exact: false })).toBeNull();
        mode = "present";
        fireEvent.click(within(panel).getByRole("button", { name: "Try final update again" }));
        await within(panel).findByText("is ready to use.", { exact: false });
      }
      mode = "held";
      release = undefined;
      await act(async () => {
        void client.invalidateQueries({ queryKey: resultKey });
      });
      await waitFor(() => expect(release).toBeTypeOf("function"));
      const old = present();
      if (change === "stage-reclassification") {
        reviewComplete = false;
        doneComplete = false;
        await act(async () => {
          await client.invalidateQueries({
            queryKey: factoryKeys.settings(PROJECT_ID),
            exact: true,
          });
        });
      } else {
        fireEvent.click(within(panel).getByRole("button", { name: /Reopen/ }));
      }
      await waitFor(() =>
        expect(within(panel).queryByRole("button", { name: /Reopen/ })).toBeNull(),
      );
      await act(async () => {
        release!([200, old]);
      });
      expect(within(panel).queryByRole("region", { name: "Final update" })).toBeNull();
      expect(within(panel).getByRole("textbox", { name: "Comment" })).toBe(comment);
      expect(comment).toHaveValue("Keep my unsent reply");
      expect(description).toHaveValue("Unsaved description");
      expect(within(panel).getByText(/Choose a release window/)).toBeInTheDocument();
      const reads = () =>
        recorded.filter((request) => request.path === `${path}/final-result`).length;
      const before = reads();
      await act(async () => {
        await client.invalidateQueries({ queryKey: key });
      });
      expect(reads()).toBe(before);
      mode = "present";
      if (change === "stage-reclassification") {
        doneComplete = true;
        await act(async () => {
          await client.invalidateQueries({
            queryKey: factoryKeys.settings(PROJECT_ID),
            exact: true,
          });
        });
      } else {
        current = { ...current, stage_id: "done", last_position: current.last_position + 1 };
        await act(async () => {
          await client.invalidateQueries({ queryKey: key, exact: true });
        });
      }
      await within(panel).findByRole("region", { name: "Final update" });
      if (change === "ticket-reopen") {
        reportsFingerprint = false;
        await act(async () => {
          await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
        });
        await waitFor(() =>
          expect(within(panel).queryByRole("region", { name: "Final update" })).toBeNull(),
        );
        expect(comment).toHaveValue("Keep my unsent reply");
        reportsFingerprint = true;
        await act(async () => {
          await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
        });
        await within(panel).findByRole("region", { name: "Final update" });
      }
      mode = "refused";
      await refresh();
      await within(panel).findByText("Couldn’t load this ticket.");
      expect(within(panel).queryByText("The login fix is ready to use.")).toBeNull();
      expect(
        client.getQueriesData({ queryKey: resultKey }).every(([, value]) => value == null),
      ).toBe(true);
      cleanup();
      const after = reads();
      renderHome(false, `/projects/Payments?ticket=${TICKET_ID}`);
      await screen.findByTestId("sessions-board");
      expect(reads()).toBe(after);
    },
  );
});

describe("Factory ticket inline media", () => {
  it("saves a link from the comment toolbar without submitting or clearing the comment", async () => {
    const destination = "https://example.test/guide";
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path, body) =>
        method === "POST" && path.endsWith("/files/links")
          ? [201, { id: "saved-guide", ...(body as object) }]
          : undefined,
    });
    renderHome(true);
    const panel = await openTicketCard();
    const comment = await within(panel).findByRole("textbox", { name: "Comment" });
    fireEvent.change(comment, { target: { value: "Keep my comment" } });
    const form = comment.closest("form")!;
    expect(within(form).getByRole("button", { name: "Attach media" })).toBeVisible();
    fireEvent.click(within(form).getByRole("button", { name: "Attach link" }));
    const dialog = await screen.findByRole("dialog", { name: "Add a link" });
    const clipboardFile = new File(["image"], "clipboard.png", { type: "image/png" });
    expect(
      fireEvent.paste(within(dialog).getByRole("textbox", { name: "URL" }), {
        clipboardData: {
          files: [clipboardFile],
          items: [{ kind: "file", getAsFile: () => clipboardFile }],
        },
      }),
    ).toBe(true);
    fireEvent.change(within(dialog).getByRole("textbox", { name: "URL" }), {
      target: { value: destination },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Add link" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Add a link" })).toBeNull());
    expect(recorded.find(({ path }) => path.endsWith("/files/links"))?.body).toMatchObject({
      link_url: destination,
      ticket_id: TICKET_ID,
    });
    expect(recorded.filter(({ path }) => path.endsWith("/comments"))).toEqual([]);
    expect(
      recorded.filter(({ method, path }) => method === "POST" && path.endsWith("/files")),
    ).toEqual([]);
    expect(comment).toHaveValue("Keep my comment");
  });

  it.each(["create", "description", "comment"] as const)(
    "retains %s media through upload/save failures and panel navigation",
    async (surface) => {
      identity.known = false;
      dropFactoryDrafts(PROJECT_ID, undefined, SIGNED_OUT_DRAFT_OWNER);
      vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:ticket-media");
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
      const fileId = "11111111222222223333333344444444";
      const contentUrl = `/v1/projects/${PROJECT_ID}/files/${fileId}/content`;
      const markdown = `![clip.mp4](${contentUrl})`;
      let finishUpload!: (reply: Reply) => void;
      let attempts = 0;
      let refuseSave = true;
      const recorded = serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (method, path) => {
          if (method === "POST" && (path.endsWith("/attachments") || path.endsWith("/files"))) {
            attempts += 1;
            if (attempts === 1)
              return [503, { error: { code: "unavailable", message: "Upload interrupted" } }];
            return new Promise<Reply>((resolve) => {
              finishUpload = resolve;
            });
          }
          if (method === "GET" && path.endsWith(`/files/${fileId}`))
            return [
              200,
              {
                id: fileId,
                filename: "clip.mp4",
                url: contentUrl,
                content_type: "video/mp4",
                bytes: 4,
              },
            ];
          if (method === "GET" && path === contentUrl)
            return [200, new Response("clip", { headers: { "Content-Type": "video/mp4" } })];
          if (
            refuseSave &&
            ((surface === "create" && method === "POST" && path.endsWith("/tickets")) ||
              (surface === "description" && method === "PATCH") ||
              (surface === "comment" && method === "POST" && path.endsWith("/comments")))
          )
            return [409, { error: { code: "conflict", message: "Save interrupted" } }];
          return undefined;
        },
      });
      renderHome(true);
      let panel: HTMLElement;
      if (surface === "create") {
        fireEvent.click(await screen.findByRole("button", { name: "New ticket" }));
        panel = screen.getByRole("region", { name: "New ticket" });
        fireEvent.change(within(panel).getByRole("textbox", { name: "Title" }), {
          target: { value: "Media context" },
        });
      } else {
        panel = await openTicketCard();
        if (surface === "description")
          fireEvent.click(await within(panel).findByRole("button", { name: "Edit description" }));
      }
      const label = surface === "comment" ? "Comment" : "Description";
      const submit =
        surface === "create" ? "Create ticket" : surface === "comment" ? "Comment" : "Save";
      let textbox = await within(panel).findByRole("textbox", { name: label });
      fireEvent.change(textbox, { target: { value: "Keep this context" } });
      const editor = textbox.closest("form")!;
      const input = within(editor).getByLabelText("Attach images, videos or text files");
      const clip = new File(["clip"], "clip.mp4", { type: "video/mp4" });
      if (surface === "create") fireEvent.change(input, { target: { files: [clip] } });
      else if (surface === "description")
        fireEvent.paste(textbox, {
          clipboardData: { files: [clip], items: [{ kind: "file", getAsFile: () => clip }] },
        });
      else fireEvent.drop(textbox, { dataTransfer: { files: [clip], types: ["Files"] } });
      await within(editor).findByRole("button", { name: "Retry upload" });
      expect(within(editor).getByRole("button", { name: submit })).toBeDisabled();
      fireEvent.click(within(editor).getByRole("button", { name: "Retry upload" }));
      await waitFor(() => expect(finishUpload).toBeDefined());
      act(() => {
        identity.known = true;
        identity.owner = "writer@example.test";
        for (const listener of identity.listeners) listener();
      });
      expect(await within(editor).findByText(/clip.mp4 · Uploading/)).toBeInTheDocument();
      expect(within(editor).getByRole("button", { name: submit })).toBeDisabled();
      if (surface === "comment") {
        const footer = within(panel).getByTestId("factory-ticket-footer");
        textbox.focus();
        fireEvent.click(within(panel).getByRole("button", { name: "Expand ticket" }));
        expect(within(panel).getByTestId("factory-ticket-footer")).toBe(footer);
        expect(within(panel).getByRole("textbox", { name: label })).toBe(textbox);
        expect(textbox).toHaveFocus();
        expect(footer).toContainElement(editor);
        expect(within(editor).getByText(/clip.mp4 · Uploading/)).toBeInTheDocument();
      }
      if (surface === "create") {
        act(() => {
          identity.owner = "other@example.test";
          for (const listener of identity.listeners) listener();
        });
        expect(within(editor).getByRole("textbox", { name: "Description" })).toHaveValue("");
        expect(within(editor).queryByText(/clip.mp4 · Uploading/)).toBeNull();
        act(() => {
          identity.owner = "writer@example.test";
          for (const listener of identity.listeners) listener();
        });
        expect(within(editor).getByRole("textbox", { name: "Description" })).toHaveValue(
          "Keep this context",
        );
        expect(await within(editor).findByText(/clip.mp4 · Uploading/)).toBeInTheDocument();
      }
      fireEvent.keyDown(textbox, { key: "Enter", ctrlKey: true });
      fireEvent.submit(editor);
      expect(
        recorded.filter(
          (r) =>
            r.method === "PATCH" ||
            (r.method === "POST" && (r.path.endsWith("/tickets") || r.path.endsWith("/comments"))),
        ),
      ).toEqual([]);
      fireEvent.click(screen.getByRole("button", { name: "Close ticket" }));
      if (surface === "create")
        act(() => {
          identity.owner = "other@example.test";
          for (const listener of identity.listeners) listener();
        });
      await act(async () =>
        finishUpload([
          201,
          { id: fileId, filename: "clip.mp4", url: contentUrl, content_type: "video/mp4" },
        ]),
      );
      if (surface === "create") {
        fireEvent.click(screen.getByRole("button", { name: "New ticket" }));
        const other = screen.getByRole("region", { name: "New ticket" });
        expect(within(other).getByRole("textbox", { name: label })).toHaveValue("");
        expect(within(other).queryByRole("button", { name: "Remove clip.mp4" })).toBeNull();
        fireEvent.click(within(other).getByRole("button", { name: "Close ticket" }));
        act(() => {
          identity.owner = "writer@example.test";
          for (const listener of identity.listeners) listener();
        });
      }
      if (surface === "create") fireEvent.click(screen.getByRole("button", { name: "New ticket" }));
      else await openTicketCard();
      panel = screen.getByTestId("factory-ticket-panel");
      textbox = await within(panel).findByRole("textbox", { name: label });
      expect(textbox).toHaveValue("Keep this context");
      expect(
        within(textbox.closest("form")!).getByRole("button", { name: "Remove clip.mp4" }),
      ).toBeInTheDocument();
      expect(
        recorded.filter(
          (r) =>
            r.method === "POST" && (r.path.endsWith("/files") || r.path.endsWith("/attachments")),
        ),
      ).toHaveLength(2);
      for (const [, init] of vi.mocked(fetch).mock.calls)
        if (init?.body instanceof FormData) expect(init.body.has("ticket_id")).toBe(false);
      const video = await within(panel).findByLabelText("clip.mp4", { selector: "video" });
      expect(video).toHaveAttribute("src", "blob:ticket-media");
      expect(video).toHaveAttribute("controls");
      const metadataReads = () => recorded.filter((r) => r.path.endsWith(`/files/${fileId}`));
      const beforeTyping = metadataReads().length;
      fireEvent.change(textbox, { target: { value: "Keep this context " } });
      expect(textbox).toHaveValue("Keep this context ");
      fireEvent.change(textbox, { target: { value: "Keep this context \n\n\n" } });
      expect(textbox).toHaveValue("Keep this context \n\n\n");
      await act(async () => {});
      expect(metadataReads()).toHaveLength(beforeTyping);
      const form = textbox.closest("form")!;
      const attachInput = within(form).getByLabelText("Attach images, videos or text files");
      fireEvent.change(attachInput, {
        target: {
          files: [
            new File(["slow"], "slow.mp4", { type: "video/mp4" }),
            new File(["skip"], "skip.mp4", { type: "video/mp4" }),
            new File(["next"], "next.mp4", { type: "video/mp4" }),
          ],
        },
      });
      await waitFor(() => expect(attempts).toBe(3));
      const slowCompletion = finishUpload;
      const slowRequest = vi
        .mocked(fetch)
        .mock.calls.find(
          ([, init]) =>
            init?.body instanceof FormData && (init.body.get("file") as File)?.name === "slow.mp4",
        );
      const removeSelection = (name: string) =>
        fireEvent.click(
          within(within(form).getByText(new RegExp(`^${name} ·`)).parentElement!).getByRole(
            "button",
            { name: "Remove" },
          ),
        );
      removeSelection("skip.mp4");
      removeSelection("slow.mp4");
      expect(slowRequest?.[1]?.signal?.aborted).toBe(true);
      await waitFor(() => expect(attempts).toBe(4));
      const nextCompletion = finishUpload;
      expect(
        vi
          .mocked(fetch)
          .mock.calls.some(
            ([, init]) =>
              init?.body instanceof FormData &&
              (init.body.get("file") as File)?.name === "skip.mp4",
          ),
      ).toBe(false);
      removeSelection("next.mp4");
      await waitFor(() => expect(within(form).getByRole("button", { name: submit })).toBeEnabled());
      fireEvent.click(within(textbox.closest("form")!).getByRole("button", { name: submit }));
      await within(panel).findByText(/Save interrupted/);
      expect(textbox).toHaveValue("Keep this context \n\n\n");
      expect(
        within(textbox.closest("form")!).getByRole("button", { name: "Remove clip.mp4" }),
      ).toBeInTheDocument();
      refuseSave = false;
      fireEvent.click(within(textbox.closest("form")!).getByRole("button", { name: submit }));
      await waitFor(() =>
        expect(
          recorded.filter(
            (r) =>
              r.method === "POST" && (r.path.endsWith("/files") || r.path.endsWith("/attachments")),
          ),
        ).toHaveLength(4),
      );
      const sent = () =>
        recorded.filter(
          (r) =>
            r.method === "PATCH" ||
            (r.method === "POST" && (r.path.endsWith("/tickets") || r.path.endsWith("/comments"))),
        );
      await waitFor(() => expect(sent()).toHaveLength(2));
      expect(JSON.stringify(sent().at(-1)?.body)).toContain(markdown);
      await act(async () => {
        const late = [
          201,
          {
            id: "55555555666666667777777788888888",
            filename: "removed.mp4",
            url: contentUrl.replace(fileId, "55555555666666667777777788888888"),
            content_type: "video/mp4",
          },
        ] satisfies Reply;
        slowCompletion(late);
        nextCompletion(late);
      });
      expect(within(panel).queryByRole("button", { name: "Remove removed.mp4" })).toBeNull();
      expect(JSON.stringify(sent().at(-1)?.body)).not.toContain("removed.mp4");
      if (surface !== "description") {
        if (surface === "create")
          fireEvent.click(screen.getByRole("button", { name: "New ticket" }));
        expect(await screen.findByRole("textbox", { name: label })).toHaveValue("");
      }
    },
  );

  it("drops an exact description undo before reopening newer text and saving only the title", async () => {
    let description = "It loops after sign-in.";
    const recorded = serve({
      owned: true,
      level: LEVEL_EDIT,
      override: (method, path) =>
        method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`
          ? [200, ticket({ description })]
          : undefined,
    });
    const client = renderHome(true);
    const panel = await openTicketCard();
    fireEvent.click(await within(panel).findByRole("button", { name: "Edit description" }));
    const input = within(panel).getByRole("textbox", { name: "Description" });
    fireEvent.change(input, { target: { value: "Temporary change" } });
    fireEvent.change(input, { target: { value: description } });
    fireEvent.click(within(panel).getByRole("button", { name: "Close ticket" }));
    description = "A newer remote description";
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.ticket(PROJECT_ID, TICKET_ID) });
    });
    const reopened = await openTicketCard();
    fireEvent.click(await within(reopened).findByRole("button", { name: "Edit description" }));
    expect(within(reopened).getByRole("textbox", { name: "Description" })).toHaveValue(description);
    fireEvent.click(within(reopened).getByRole("button", { name: "Edit title" }));
    fireEvent.change(within(reopened).getByRole("textbox", { name: "Title" }), {
      target: { value: "Only the title changed" },
    });
    fireEvent.click(within(reopened).getByRole("button", { name: "Save title" }));
    await waitFor(() => expect(recorded.filter((r) => r.method === "PATCH")).toHaveLength(1));
    expect(recorded.find((r) => r.method === "PATCH")?.body).toEqual({
      title: "Only the title changed",
    });
  });

  it.each([
    ["inline.png", "image/png"],
    ["context.svg", "text/plain"],
  ])(
    "keeps %s media in its Markdown list, quote and reference-link document",
    async (filename, contentType) => {
      const loader = vi.spyOn(imageSource, "loadImageSource");
      if (filename.endsWith(".svg"))
        loader.mockResolvedValue({
          url: "blob:ticket-image",
          kind: "svg",
          width: 1,
          height: 1,
          pixelWidth: 1,
          pixelHeight: 1,
        });
      vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:ticket-image");
      vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
      const fileId = "11111111222222223333333344444444";
      const media = `![inline](/v1/projects/${PROJECT_ID}/files/${fileId}/content)`;
      const quoted = media.replace("![inline]", "![quoted]");
      const description = `- Before ${media} after [guide][reference]\n\n> Quoted ${quoted} ending\n\n\`${media}\`\n\n[reference]: https://example.test/guide`;
      serve({
        owned: true,
        level: LEVEL_EDIT,
        override: (method, path) => {
          if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/${TICKET_ID}`)
            return [200, ticket({ description })];
          if (path.endsWith(`/files/${fileId}`))
            return [
              200,
              {
                id: fileId,
                filename,
                url: `/v1/projects/${PROJECT_ID}/files/${fileId}/content`,
                content_type: contentType,
                bytes: 4,
              },
            ];
          if (path.endsWith(`/files/${fileId}/content`))
            return [200, new Response("image", { headers: { "Content-Type": contentType } })];
          return undefined;
        },
      });
      renderHome(true);
      const panel = await openTicketCard();
      const guide = await within(panel).findByRole("link", { name: "guide" });
      expect(guide).toHaveAttribute("href", "https://example.test/guide");
      expect(guide.closest("li")).toHaveTextContent("Before");
      expect(guide.closest("li")).toHaveTextContent("after");
      const previews = [
        await within(panel).findByRole("img", { name: "inline" }),
        await within(panel).findByRole("img", { name: "quoted" }),
      ];
      expect(loader).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ type: contentType, path: filename }),
      );
      for (const preview of previews) expect(preview).toHaveAttribute("src", "blob:ticket-image");
      expect(previews[0].closest("li")).toBe(guide.closest("li"));
      expect(previews[1].closest("blockquote")).toHaveTextContent("Quoted ending");
      fireEvent.click(within(panel).getByRole("button", { name: "Edit description" }));
      fireEvent.click(within(panel).getByRole("button", { name: "Remove inline" }));
      expect(within(panel).getByRole("textbox", { name: "Description" })).toHaveValue(
        description.replace(`Before ${media}`, "Before "),
      );
      expect(within(panel).getByRole("button", { name: "Remove quoted" })).toBeInTheDocument();
    },
  );
});

// A real provider must age status without waking stable card consumers; render cost is invisible in DOM assertions.
it("ticks status leaves without rerendering stable card configuration", async () => {
  vi.useFakeTimers();
  const now = Date.now();
  let renders = 0;
  function CardConfiguration() {
    const { enabled } = useCardStatus();
    renders += 1;
    return <span>{enabled ? "Enabled" : "Disabled"}</span>;
  }
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <CardStatusProvider projectId={PROJECT_ID} enabled visible>
        <CardConfiguration />
        <TicketCardStatusLine
          status={{
            observed_at: now / 1000,
            receivedAt: now,
            wait: {
              kind: "until",
              until: now / 1000 + 2,
              reason: null,
              responders: [],
              raised_at: null,
            },
            agents: [],
            agents_total: 0,
            agents_total_capped: false,
          }}
        />
      </CardStatusProvider>
    </QueryClientProvider>,
  );
  const initial = renders;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2000);
  });
  expect(screen.getByTestId("factory-card-status-text")).toHaveTextContent("Wait time reached");
  expect(renders).toBe(initial);
  client.clear();
});

// Attention badges name responders once on every pointer type; absent asks keep the fallback.
it.each([
  ["phone", true, true],
  ["desktop", false, true],
  ["phone without the ask", true, false],
] as const)("names who a question waits on once on a %s card", async (_layout, phone, asked) => {
  viewport.phone = phone;
  mockProjectFolderMenu();
  const now = Math.floor(Date.now() / 1000);
  const responders = ["pat@example.test"];
  serve({
    owned: true,
    level: LEVEL_READ,
    betaAvailable: true,
    override: (method, path, _body, url) => {
      if (method !== "GET" || path !== `/v1/projects/${PROJECT_ID}/tickets`) return;
      const waiting = ticket({
        labels: [{ key: "needs-human", value: "" }],
        ask: asked ? { reason: "question", question: "Please answer", responders } : null,
        card_status: {
          observed_at: now,
          wait: { kind: "person", reason: "question", responders, until: null, raised_at: now },
          agents: [],
          agents_total: 0,
          agents_total_capped: false,
        },
      });
      const open = url.searchParams.get("stage_id") === "open";
      return [200, { data: open ? [waiting] : [], next_cursor: null }];
    },
  });
  renderHome(true);
  const card = within(
    (await screen.findByRole("link", { name: /Fix the login redirect/ })).parentElement!,
  );
  if (!asked) {
    expect(card.getByTestId("factory-label-needs")).toHaveTextContent("Needs a person");
    expect(card.getByTestId("factory-card-status")).toHaveTextContent("Waiting on Pat");
  } else {
    expect(card.getByRole("img", { name: "Question · Waiting on Pat" })).toBeInTheDocument();
    expect(card.queryByTestId("factory-label-needs")).toBeNull();
    expect(card.queryByTestId("factory-card-status")).toBeNull();
  }
});

// Crosses list hydration, status priority, shared refresh and feature gates; pure mapping checks miss stale live claims.
async function renderCardStatuses() {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.setSystemTime(new Date("2026-12-07T12:00:00Z"));
  const viewer = "reader@example.test";
  identity.owner = viewer;
  const epoch = Math.floor(Date.now() / 1000);
  const serverEpoch = epoch - 3600;
  const agent = {
    session_id: "linked",
    name: "Builder",
    state: "running",
    last_update: serverEpoch - 60,
    raised_ask: false,
    can_respond: false,
  };
  const status = {
    observed_at: serverEpoch,
    wait: null,
    agents: [agent],
    agents_total: 1,
    agents_total_capped: false,
  };
  const wait = (
    kind: string,
    reason: string | null = null,
    responders: string[] = [],
    until: number | null = null,
  ) => ({ kind, reason, responders, until, raised_at: epoch });
  const cases = [
    // The hand mark says it instead, so the status line stays empty.
    ["Question", { ...status, wait: wait("person", "question", [viewer]) }, null],
    ["Other person", { ...status, wait: wait("person", "question", ["pat@example.test"]) }, null],
    ["Unrouted", { ...status, wait: wait("person", "question") }, null],
    ...["product", "risk", "owner"].map(
      (kind) =>
        [
          kind,
          { ...status, wait: wait("sign_off", `${kind}-ok`) },
          `Waiting on ${kind} approval`,
        ] as const,
    ),
    ...(["ahead", "behind"] as const).flatMap((direction) => {
      const observedAt = direction === "ahead" ? serverEpoch : epoch + 3600;
      const clockStatus = { ...status, observed_at: observedAt };
      return [
        [
          `Timed (${direction})`,
          { ...clockStatus, wait: wait("until", null, [], observedAt + 30) },
          "Waiting until",
        ],
        [
          `Reached (${direction})`,
          { ...clockStatus, wait: wait("until", null, [], observedAt - 1) },
          "Wait time reached",
        ],
      ] as const;
    }),
    ["Malformed", { ...status, wait: wait("unknown") }, "Waiting"],
    ["Old update", { ...status, agents: [{ ...agent, last_update: serverEpoch - 1900 }] }, null],
    ["Running", status, null],
    [
      "Hidden",
      {
        ...status,
        agents: [{ ...agent, name: null, state: "unknown", last_update: null }],
        agents_total: 500,
        agents_total_capped: true,
      },
      null,
    ],
    [
      "Idle",
      { ...status, agents: [{ ...agent, state: "idle", last_update: serverEpoch - 3600 }] },
      null,
    ],
    ["Older server", undefined, null],
  ] as const;
  let unavailable = false;
  let refreshed = false;
  let releasePage: (() => void) | undefined;
  let holdPage = true;
  const recorded = serve({
    owned: true,
    level: LEVEL_READ,
    betaAvailable: true,
    override: (method, path, _body, url) => {
      if (method === "GET" && path === `/v1/projects/${PROJECT_ID}/tickets/search`) {
        return [
          200,
          {
            data: [
              {
                ...ticket(),
                title: "Search result",
                match: { field: "title", snippet: "Search result" },
              },
            ],
            next_cursor: null,
          },
        ];
      }
      if (method !== "GET" || path !== `/v1/projects/${PROJECT_ID}/tickets`) return;
      if (unavailable) return [503, {}];
      if (url.searchParams.get("after") === "status-more") {
        const page: Reply = [
          200,
          { data: [ticket({ id: "extra", title: "Another agent ticket" })], next_cursor: null },
        ] as const;
        if (!holdPage) return page;
        holdPage = false;
        return new Promise((resolve) => {
          releasePage = () => resolve(page);
        });
      }
      return [
        200,
        {
          data:
            url.searchParams.get("stage_id") === "open"
              ? cases.map(([title, card_status], index) =>
                  ticket({
                    id: `status-${index}`,
                    title: refreshed && title === "Running" ? "Refreshed running" : title,
                    card_status,
                    ...(["Question", "Other person", "Unrouted"].includes(title)
                      ? {
                          labels: [{ key: "needs-human", value: "" }],
                          ask: {
                            reason: "question",
                            question: "Please answer",
                            responders:
                              title === "Question"
                                ? [viewer]
                                : title === "Other person"
                                  ? ["pat@example.test"]
                                  : [],
                          },
                        }
                      : {}),
                  }),
                )
              : [],
          next_cursor: url.searchParams.get("stage_id") === "open" ? "status-more" : null,
        },
      ];
    },
  });
  const approachEnd = observeLanePages();
  const client = renderHome(true);
  await screen.findByText("Older server");
  const board = within(screen.getByTestId("factory-ticket-board"));
  const card = (title: string) =>
    within(board.getByText(title, { exact: true }).closest('[data-slot="ticket-card"]')!);
  const activity = (title: string) => card(title).queryByTestId("factory-card-activity");
  const lists = () =>
    recorded.filter(({ path }) => path.split("?")[0] === `/v1/projects/${PROJECT_ID}/tickets`)
      .length;
  const perList = () =>
    Object.fromEntries(
      [
        ...new Set(
          recorded
            .filter(({ path }) => path.split("?")[0] === `/v1/projects/${PROJECT_ID}/tickets`)
            .map(({ path }) => path),
        ),
      ].map((path) => [path, recorded.filter((request) => request.path === path).length]),
    );
  async function loadNextPage() {
    await approachEnd(board.getByText("Older server").closest(".overflow-y-auto") as HTMLElement);
    await waitFor(() => expect(releasePage).toBeDefined());
    await act(async () => {
      vi.advanceTimersByTime(31_000);
      await vi.advanceTimersByTimeAsync(10);
    });
    await act(async () => {
      releasePage!();
    });
    await board.findByText("Another agent ticket");
  }
  return {
    cases,
    board,
    card,
    activity,
    client,
    recorded,
    status,
    wait,
    viewer,
    lists,
    perList,
    loadNextPage,
    setRefreshed() {
      refreshed = true;
    },
    setUnavailable(value: boolean) {
      unavailable = value;
    },
  };
}

it("shows card status waits and session activity only with beta enabled", async () => {
  const { cases, board, card, activity, client, recorded, status, wait, viewer } =
    await renderCardStatuses();
  for (const [title, _status, expected] of cases) {
    if (expected)
      expect
        .soft(card(title).getByTestId("factory-card-status"), title)
        .toHaveTextContent(expected);
    else expect(card(title).queryByTestId("factory-card-status-text")).toBeNull();
  }
  // Only the routed viewer gets the stronger accent treatment; other asks name their responder.
  expect(card("Question").getByRole("img", { name: "Question for you" })).toBeInTheDocument();
  expect(card("Question").queryByRole("img", { name: "Needs you" })).toBeNull();
  expect(
    card("Other person").getByRole("img", { name: "Question · Waiting on Pat" }),
  ).toBeInTheDocument();
  expect(card("Other person").queryByTestId("factory-card-needs-you")).toBeNull();
  expect(card("Unrouted").getByRole("img", { name: "Response needed" })).toBeInTheDocument();
  expect(card("Unrouted").queryByTestId("factory-card-needs-you")).toBeNull();
  // Session activity is the corner mark, named in its accessible label and native card title.
  expect(activity("Running")).toHaveAttribute("data-activity", "running");
  expect(activity("Running")).toHaveAccessibleName(/^Builder · working, Last update /);
  const runningHeader = card("Running")
    .getByTestId("factory-card-activity")
    .closest('[data-slot="ticket-card-header"]')!;
  expect(runningHeader).toContainElement(activity("Running"));
  expect(runningHeader.nextElementSibling).toHaveTextContent("Running");
  expect(runningHeader.nextElementSibling).not.toContainElement(activity("Running"));
  expect(activity("Old update")).toHaveAttribute("data-activity", "stalled");
  expect(activity("Old update")).toHaveAccessibleName(
    /^Builder · possibly stalled, No recorded session update for \d+ min$/,
  );
  expect(activity("Hidden")).toHaveAccessibleName("Session activity unknown");
  expect(activity("Idle")).toBeNull();
  expect(activity("Older server")).toBeNull();
  expect(board.queryByText(/Linked session running|Possibly stalled/)).toBeNull();
  expect(card("Hidden").getByTestId("factory-session-placeholder")).toBeVisible();
  expect(card("Hidden").getByTestId("factory-card-agents-more")).toHaveTextContent("99+");
  expect(card("Hidden").getByText(/500\+ agents\./)).toHaveClass("sr-only");
  expect(card("Hidden").queryByText("Builder")).toBeNull();
  // Only the corner mark reads a working session; the agents' text keeps the rest.
  expect(card("Running").queryByText(/Builder: running/)).toBeNull();
  // The hand outranks the activity mark, so the agents' text reads the working session instead.
  expect(activity("Question")).toBeNull();
  expect(
    card("Question").getByText(/Builder: running\. Last recorded session update:/),
  ).toBeInTheDocument();
  expect(
    card("Idle").getByText(/Builder: idle\. Last recorded session update:/),
  ).toBeInTheDocument();
  expect(card("Older server").queryByTestId("factory-card-status")).toBeNull();
  expect(recorded.some(({ path }) => path.includes("/sessions/linked"))).toBe(false);
  cleanup();
  client.clear();
  const gated = serve({
    owned: true,
    level: LEVEL_READ,
    betaAvailable: false,
    override: (method, path, _body, url) => {
      if (method !== "GET" || path !== `/v1/projects/${PROJECT_ID}/tickets`) return;
      return [
        200,
        {
          data:
            url.searchParams.get("stage_id") === "open"
              ? [
                  ticket({ title: "Gated running", card_status: status }),
                  ticket({
                    id: "gated-question",
                    title: "Gated question",
                    card_status: {
                      ...status,
                      wait: wait("person", "question", [viewer]),
                    },
                    labels: [{ key: "needs-human", value: "" }],
                    ask: {
                      reason: "question",
                      question: "Please answer",
                      responders: [viewer],
                    },
                  }),
                ]
              : [],
          next_cursor: null,
        },
      ];
    },
  });
  const gatedClient = renderHome(true);
  await screen.findByText("Gated running");
  const gatedBoard = within(screen.getByTestId("factory-ticket-board"));
  expect(gatedBoard.getByTestId("factory-label-needs")).toHaveTextContent("Needs a person");
  expect(gatedBoard.queryByRole("img", { name: "Needs you" })).toBeNull();
  expect(gatedBoard.queryByRole("img", { name: "Question for you" })).toBeNull();
  expect(screen.queryByTestId("factory-card-status")).toBeNull();
  const before = factoryRequests(gated).length;
  await act(async () => {
    vi.advanceTimersByTime(31_000);
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(factoryRequests(gated)).toHaveLength(before);
  cleanup();
  gatedClient.clear();
});

it("batches card status refreshes after paging and pauses while hidden", async () => {
  const { client, activity, lists, perList, loadNextPage, recorded, setRefreshed } =
    await renderCardStatuses();
  const navigation = screen.getByRole("navigation", { name: "Project views" });
  const projectViews = within(navigation);
  await loadNextPage();
  const initial = lists();
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  fireEvent(document, new Event("visibilitychange"));
  await act(async () => {
    vi.advanceTimersByTime(31_000);
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(lists()).toBe(initial);
  setRefreshed();
  visibility.mockReturnValue("visible");
  await act(async () => {
    fireEvent(document, new Event("visibilitychange"));
  });
  await waitFor(() => expect(lists()).toBeGreaterThan(initial));
  expect(await screen.findByRole("link", { name: "Refreshed running" })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Running" })).not.toBeInTheDocument();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const beforeBatch = perList();
  expect(Object.keys(beforeBatch).length).toBeGreaterThan(1);
  await act(async () => {
    vi.advanceTimersByTime(29_000);
  });
  expect(perList()).toEqual(beforeBatch);
  await act(async () => {
    // Visibility can resume between ticks; allow the clock's one-second granularity.
    vi.advanceTimersByTime(2000);
    await vi.advanceTimersByTimeAsync(10);
  });
  await waitFor(() =>
    expect(perList()).toEqual(
      Object.fromEntries(Object.entries(beforeBatch).map(([path, count]) => [path, count + 1])),
    ),
  );
  fireEvent.click(projectViews.getByRole("link", { name: "Config" }));
  const beforeCovered = lists();
  await act(async () => {
    vi.advanceTimersByTime(31_000);
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(lists()).toBe(beforeCovered);
  fireEvent.click(projectViews.getByRole("link", { name: "Board" }));
  await waitFor(() => expect(lists()).toBeGreaterThan(beforeCovered));
  expect(activity("Refreshed running")).toHaveAttribute("data-activity", "running");
  expect(recorded.some(({ path }) => path.includes("/sessions/linked"))).toBe(false);
  client.clear();
});

it("refreshes card status beside Files, expires stale activity and skips search", async () => {
  const { board, card, activity, perList, loadNextPage, setUnavailable, recorded, client } =
    await renderCardStatuses();
  await loadNextPage();
  fireEvent.click(screen.getByRole("tab", { name: "Files" }));
  await screen.findByRole("tabpanel", { name: "Files" });
  expect(board.getByText("Running", { exact: true })).toBeVisible();
  const beforeFiles = perList();
  // Observe successful reads between batches, without rendering every simulated second.
  await act(async () => {
    vi.advanceTimersByTime(31_000);
    await vi.advanceTimersByTimeAsync(10);
  });
  await act(async () => {
    vi.advanceTimersByTime(31_000);
    await vi.advanceTimersByTimeAsync(10);
  });
  for (const [path, count] of Object.entries(beforeFiles)) {
    expect(perList()[path]).toBeGreaterThan(count);
  }
  expect(activity("Running")).toHaveAttribute("data-activity", "running");
  setUnavailable(true);
  await act(async () => {
    vi.advanceTimersByTime(61_000);
  });
  expect(activity("Running")).toHaveAccessibleName("Session activity unknown");
  expect(activity("Old update")).toHaveAccessibleName("Session activity unknown");
  expect(card("Question").getByRole("img", { name: "Question for you" })).toBeInTheDocument();
  for (const direction of ["ahead", "behind"]) {
    expect
      .soft(card(`Timed (${direction})`).getByTestId("factory-card-status-text"), direction)
      .toHaveTextContent("Wait time reached");
  }
  expect(recorded.some(({ path }) => path.includes("/sessions/linked"))).toBe(false);
  setUnavailable(false);
  act(() => useProjectBoardSearchStore.getState().setQuery("login"));
  advanceTicketSearch();
  await screen.findByText("Search result");
  const searches = () => recorded.filter(({ path }) => path.includes("/tickets/search?")).length;
  const beforeSearchTick = searches();
  await act(async () => {
    vi.advanceTimersByTime(31_000);
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(searches()).toBe(beforeSearchTick);
  cleanup();
  client.clear();
});

// Pointer-transparent avatars keep their list-row names in the native link description.
it("describes the owner and linked agent avatars without fetching tooltip-only names", async () => {
  const roleId = "0123456789abcdef0123456789abcdef";
  const agent = (session_id: string, name: string | null, identity_id: string | null = null) => ({
    session_id,
    name,
    identity_id,
    state: "idle",
    last_update: null,
    raised_ask: false,
    can_respond: false,
  });
  const recorded = serve({
    owned: true,
    level: LEVEL_READ,
    betaAvailable: true,
    override: (method, path, _body, url) => {
      if (method !== "GET" || path !== `/v1/projects/${PROJECT_ID}/tickets`) return;
      const card_status = {
        observed_at: Math.floor(Date.now() / 1000),
        wait: null,
        agents: [
          agent("role", "Builder", roleId),
          // An older server's row leaves out the role, so its initials stand.
          { ...agent("legacy", "Pat Lee"), identity_id: undefined },
          // A session the viewer can read that has no title, agent or role name.
          { ...agent("untitled", null), redacted: false },
        ],
        agents_total: 6,
        agents_total_capped: false,
      };
      const open = url.searchParams.get("stage_id") === "open";
      const owned = ticket({ card_status, owner_id: "lee.park@example.com" });
      return [200, { data: open ? [owned] : [], next_cursor: null }];
    },
  });
  renderHome(true);
  const card = await screen.findByRole("link", { name: /Fix the login redirect/ });
  // The owner, not the requester, is the card's one person.
  expect(card).toHaveAccessibleDescription(/Owner: Lee Park/);
  expect(card).not.toHaveAccessibleDescription(/Requested by/);
  expect(card).toHaveAccessibleDescription(/6 agents/);
  expect(within(card.parentElement!).queryByText("Lee Park")).toBeNull();
  expect(within(card.parentElement!).queryByText("6 agents")).toBeNull();
  const chips = within(card.parentElement!).getByTestId("factory-card-agents");
  // Only the role's session has initials, in the role's color as everywhere else.
  expect(
    within(chips)
      .getAllByTestId("factory-avatar")
      .map((chip) => chip.textContent),
  ).toEqual(["B", "PL"]);
  expect(within(chips).getByText("B")).toHaveStyle({ backgroundColor: userColor(roleId) });
  expect(within(chips).getByText("PL")).toHaveStyle({ backgroundColor: userColor("Pat Lee") });
  // A session without a role gets a neutral placeholder, not initials made up from its name.
  expect(within(chips).getAllByTestId("factory-session-placeholder")).toHaveLength(1);
  expect(card).toHaveAccessibleDescription(/Untitled session: idle/);
  expect(within(chips).getByTestId("factory-card-agents-more")).toHaveTextContent("+3");
  expect(card).toHaveAttribute(
    "title",
    "Owner: Lee Park\nAgents (6): Builder, Pat Lee, Untitled session and 3 more",
  );
  // The stack's styled tooltip reuses the listed names rather than fetching its own.
  await userEvent.setup().hover(chips.parentElement!);
  expect((await screen.findByRole("tooltip")).textContent).toBe(
    "Agents (6): Builder, Pat Lee, Untitled session and 3 more",
  );
  expect(recorded.some(({ path }) => path.includes("names=true"))).toBe(false);
  const people = within(card.parentElement!)
    .getAllByTestId("factory-avatar")
    .filter((avatar) => !chips.contains(avatar));
  expect(people.map((avatar) => avatar.textContent)).toEqual(["LP"]);
});

// The corner mark lists each working session; quiet runs and stale facts say so instead.
it.each([
  ["working", [["a", "Builder", "running", 60]], false, "running", ["Builder · working"]],
  [
    "working and quiet",
    [
      ["a", "Builder", "running", 60],
      ["b", "Reviewer", "running", 1900],
    ],
    false,
    "running",
    ["Builder · working", "Reviewer · possibly stalled"],
  ],
  [
    "quiet",
    [["b", "Reviewer", "running", 1900]],
    false,
    "stalled",
    ["Reviewer · possibly stalled"],
  ],
  ["stale", [["a", "Builder", "running", 60]], true, "unknown", ["Session activity unknown"]],
  [
    "waiting for approval",
    [["a", "Builder", "waiting for approval", 60]],
    false,
    "unknown",
    ["Session activity unknown"],
  ],
  ["idle", [["a", "Builder", "idle", 60]], false, null, []],
] as const)("marks card activity when %s", (_case, rows, stale, kind, titles) => {
  const observed = 2_000_000_000;
  const status = {
    observed_at: observed,
    receivedAt: 1_000,
    wait: null,
    agents: rows.map(([session_id, name, state, age]) => ({
      session_id,
      name,
      identity_id: null,
      state,
      last_update: observed - age,
      raised_ask: false,
      can_respond: false,
    })),
    agents_total: rows.length,
    agents_total_capped: false,
  };
  const activity = cardActivity(status, stale ? 1_000 + 61_000 : 1_000);
  expect(activity?.kind ?? null).toBe(kind);
  expect(activity?.lines.map((line) => line.title) ?? []).toEqual(titles);
});

describe("Config sharing", () => {
  it.each([
    { owner: true, level: LEVEL_MANAGE, label: "Owner", shares: "empty" },
    { owner: false, level: LEVEL_MANAGE, label: "Manager", shares: "empty" },
    { owner: false, level: LEVEL_MANAGE, label: "Manager", shares: "populated" },
    { owner: false, level: LEVEL_MANAGE, label: "Manager", shares: "many" },
    { owner: false, level: LEVEL_MANAGE, label: "Manager", shares: "continuation" },
    { owner: false, level: LEVEL_READ, label: "Viewer", shares: "denied" },
    { owner: false, level: LEVEL_EDIT, label: "Editor", shares: "denied" },
  ])(
    "shows caller identity and access list: $label, $shares",
    async ({ owner, level, label, shares }) => {
      const recorded = serve({
        owned: owner,
        level,
        betaAvailable: true,
        override: (_method, path, _body, url) => {
          if (path !== `/v1/projects/${PROJECT_ID}/factory/shares`) return undefined;
          return [
            200,
            {
              data:
                shares === "many"
                  ? Array.from({ length: 30 }, (_, index) => ({
                      user_id: `person${index}@example.test`,
                      level: "manager",
                      factory_enabled: true,
                    }))
                  : shares === "populated" || shares === "continuation"
                    ? [
                        {
                          user_id: url.searchParams.has("after")
                            ? "second@example.test"
                            : "viewer@example.test",
                          level: url.searchParams.has("after") ? "editor" : "viewer",
                          factory_enabled: true,
                        },
                      ]
                    : [],
              next_cursor:
                shares === "continuation" && !url.searchParams.has("after") ? "access-next" : null,
            },
          ];
        },
      });
      const client = renderHome(true, "/projects/Payments?tab=rules&rules_section=people", {
        sidebar: owner,
      });
      const section = within(await screen.findByRole("region", { name: "Ownership & access" }));
      expect(
        section.getByText(
          `${owner ? "You own this project." : "You do not own this project."} Your access: ${label}.`,
        ),
      ).toBeVisible();
      if (shares === "denied") {
        expect(
          section.getByText("Only a Manager or the owner can view shared access."),
        ).toBeVisible();
        expect(recorded.filter(({ path }) => path.includes("/factory/shares"))).toEqual([]);
      } else {
        if (shares === "empty") {
          expect(await section.findByText("Not shared with anyone.")).toBeVisible();
          expect(section.queryByRole("list", { name: "People with access" })).toBeNull();
        } else {
          const list = await section.findByRole("list", { name: "People with access" });
          expect(list).toHaveClass("max-h-48", "overflow-y-auto");
          const people = within(list);
          if (shares === "many") {
            expect(people.getAllByRole("listitem")).toHaveLength(30);
            expect(people.getAllByText("Manager")).toHaveLength(30);
            expect(people.getByText("person29@example.test")).toBeVisible();
          } else {
            expect(people.getByText("viewer@example.test")).toBeVisible();
            expect(people.getByText("Viewer")).toBeVisible();
          }
          if (shares === "continuation") {
            expect(section.queryByText("Not shared with anyone.")).toBeNull();
            expect(people.queryByText("second@example.test")).toBeNull();
            expect(recorded.filter(({ path }) => path.includes("/factory/shares"))).toHaveLength(1);
            fireEvent.click(section.getByRole("button", { name: "Load more access" }));
            expect(await people.findByText("second@example.test")).toBeVisible();
            expect(people.getByText("Editor")).toBeVisible();
            expect(people.getByText("viewer@example.test")).toBeVisible();
          }
        }
        expect(section.queryByRole("button", { name: "Load more access" })).toBeNull();
        fireEvent.click(section.getByRole("button", { name: "Share" }));
        expect(await screen.findByTestId("factory-share-dialog")).toBeVisible();
      }
      client.clear();
    },
  );
});

describe("Config contents", () => {
  const rows = [
    { level: LEVEL_READ, owner: false },
    { level: LEVEL_EDIT, owner: false },
    { level: LEVEL_MANAGE, owner: false },
    { level: LEVEL_MANAGE, owner: true },
    { level: LEVEL_READ, owner: false, legacy: true },
    { level: LEVEL_READ, owner: false, invalidRules: true },
    { level: LEVEL_MANAGE, owner: false, legacy: true },
    { level: LEVEL_MANAGE, owner: false, sharesDenial: true },
    ...[401, 403, 404].map((denial) => ({ level: LEVEL_MANAGE, owner: false, denial })),
    { level: LEVEL_MANAGE, owner: false, creatorControls: true },
    { level: LEVEL_MANAGE, owner: false, creatorControls: true, sharedConfig: false },
    { level: LEVEL_MANAGE, owner: false, creatorControls: false },
  ];

  async function checkRules(
    { level, owner, ...row }: (typeof rows)[number],
    scenario: "controls" | "contents" | "dialogs" | "paging" | "mandate" | "access" | "refusal",
  ) {
    // Permission, paging and refusal transitions can fail across query observers and open dialogs.
    const creatorControls = "creatorControls" in row ? row.creatorControls : owner;
    const sharedConfig = !("sharedConfig" in row && row.sharedConfig === false);
    const projectSettingsEditable = owner || (creatorControls && sharedConfig);
    const legacy = "legacy" in row;
    const manager = level === LEVEL_MANAGE && !owner && Object.keys(row).length === 0;
    const editingDraft = scenario === "mandate" || scenario === "access";
    const editing = editingDraft || scenario === "refusal";
    const project = `/v1/projects/${PROJECT_ID}`;
    let refused = false,
      sharesRefused = false,
      rolesUnavailable = false,
      sharesUnavailable = false;
    let factoryEnabled = true;
    let defaults = { model: "initial-model", effort: "medium" };
    let mandate =
      scenario === "refusal" ? "Updated synthetic mandate" : "Synthetic project mandate";
    const recorded = serve({
      owned: owner,
      level,
      betaAvailable: true,
      extraSettings: () => ({
        mandate,
        enabled: factoryEnabled,
        ...("creatorControls" in row ? { creator_controls: row.creatorControls } : {}),
        review_stage: "open",
        ...("invalidRules" in row
          ? { work_rules: null, work_rules_error: "invalid_work_rules" }
          : legacy
            ? {}
            : {
                work_rules_fingerprint: level >= LEVEL_MANAGE ? "1" : undefined,
                work_rules: {
                  format: 3,
                  approvals: [],
                  kinds: [
                    {
                      id: "maintenance",
                      name: "Maintenance",
                      start: { instructions: "Discuss scope first" },
                    },
                  ],
                },
              }),
        ...(creatorControls ? { board_readers: ["reader-project"] } : {}),
      }),
      override: (method, path, body, url) => {
        if (path === `${project}/factory` && method === "PUT") {
          factoryEnabled = (body as { enabled: boolean }).enabled;
          return [200, { enabled: factoryEnabled, creator_controls: creatorControls }];
        }
        if (path === `${project}/factory/session-defaults`) {
          if (method === "PATCH") {
            const change = body as { model: string; effort: string };
            defaults = { model: change.model, effort: change.effort };
          }
          return [
            200,
            {
              ...defaults,
              host_type: "local",
              host_id: null,
              host_name: "Owner's computer",
              workspace: "/example",
              use_worktree: true,
              base_branch: "main",
              agent_id: null,
              agent_name: "Owner's agent",
              harness: "claude-native",
              can_edit: ["model", "effort"],
              unavailable: {},
            },
          ];
        }
        if (!owner && path === project)
          return creatorControls
            ? [
                200,
                {
                  id: PROJECT_ID,
                  name: "Payments",
                  shared: true,
                  permission_level: level,
                  config: sharedConfig ? { factory: { enabled: true } } : {},
                },
              ]
            : [404, {}];
        if (path === `${project}/identities`) {
          if (refused) return ["denial" in row ? row.denial! : 403, { detail: "Access refused" }];
          if (rolesUnavailable) return [503, { detail: "Temporarily unavailable" }];
          if (url.searchParams.get("after") === "last")
            return [200, { data: [], next_cursor: null }];
          const page = serveLead(method, path)![1] as { data: object[] };
          return [
            200,
            {
              ...page,
              data: url.searchParams.has("after")
                ? [{ ...page.data[0], id: "helper", name: "Synthetic helper", is_lead: false }]
                : editing
                  ? [
                      ...page.data,
                      { ...page.data[0], id: "helper", name: "Synthetic helper", is_lead: false },
                    ]
                  : page.data,
              router_identity_id: "helper",
              ...(legacy ? {} : { reviewer_identity_ids: ["helper"] }),
              next_cursor: editing ? null : url.searchParams.has("after") ? "last" : "next",
            },
          ];
        }
        if (path === `${project}/factory/shares`) {
          if (sharesRefused) return [403, { detail: "Access refused" }];
          if (legacy) return [404, { detail: "Not found" }];
          if (sharesUnavailable) return [503, { detail: "Temporarily unavailable" }];
          return [
            200,
            {
              data: [
                {
                  user_id: url.searchParams.has("after")
                    ? "second@example.test"
                    : "viewer@example.test",
                  level: "viewer",
                },
                ...(editing ? [{ user_id: "second@example.test", level: "viewer" }] : []),
              ],
              next_cursor: editing || url.searchParams.has("after") ? null : "access-next",
            },
          ];
        }
        if (path === `${project}/factory/settings` && method === "PATCH") {
          mandate = (body as { mandate: string }).mandate;
          return [
            200,
            {
              enabled: true,
              beta_available: true,
              mandate,
              stages: { stages: [] },
              permission_level: level,
            },
          ];
        }
        return serveLead(method, path);
      },
    });
    const client = renderHome(
      true,
      editingDraft
        ? `/projects/Payments?tab=rules&rules_section=mandate&ticket=${TICKET_ID}`
        : undefined,
      { sidebar: owner || (scenario === "dialogs" && creatorControls) },
    );
    await screen.findByTestId("factory-ticket-board");
    const navigation = screen.getByRole("navigation", { name: "Project views" });
    const projectViews = within(navigation);
    const projectHeader = within(navigation.parentElement!);
    const ticketPanel = () => within(screen.getByTestId("factory-ticket-panel"));
    // Lead discovery and reviewer setup share one current roster read.
    if (!editingDraft) {
      await waitFor(() =>
        expect(recorded.filter(({ path }) => path.includes("/identities"))).toHaveLength(1),
      );
      expect(recorded.filter(({ path }) => path.includes("/shares"))).toEqual([]);
    }
    if (manager && editingDraft) {
      fireEvent.change(await ticketPanel().findByRole("textbox", { name: "Comment" }), {
        target: { value: "Unsent Config draft" },
      });
    }
    if (!editingDraft) fireEvent.click(projectViews.getByRole("link", { name: "Config" }));
    const rules = await within(screen.getByTestId("factory-rules-content")).findByRole("region", {
      name: "Config content",
    });
    expect(await within(rules).findByText(mandate)).toBeVisible();
    const sections = within(
      within(rules.parentElement!.parentElement!).getByRole("navigation", {
        name: "Config sections",
      }),
    );
    const select = (name: string) => fireEvent.click(sections.getByRole("link", { name }));
    if (scenario === "controls") {
      const edits = [
        "Mandate",
        "Stages",
        "Ticket kinds",
        "Approvals",
        "Ownership & access",
        "Advanced",
      ].flatMap((name) => {
        select(name);
        expect(sections.getByRole("link", { name })).toHaveAttribute("aria-current", "page");
        expect(within(rules).getByRole("heading", { name })).toBeVisible();
        return within(rules)
          .queryAllByRole("button", { name: /^(Edit|Add approval$|Share$)/ })
          .map((button) => button.textContent);
      });
      expect(edits).toEqual(
        level >= LEVEL_MANAGE
          ? [
              "Edit mandate",
              "Edit stages",
              ...(!legacy ? ["Edit"] : []),
              ...(creatorControls ? ["Add approval"] : []),
              "Share",
              ...(creatorControls ? ["Edit board readers"] : []),
            ]
          : level >= LEVEL_EDIT
            ? ["Edit stages"]
            : [],
      );
      await waitFor(() =>
        expect(within(rules).queryByRole("button", { name: "Session defaults" }) !== null).toBe(
          projectSettingsEditable,
        ),
      );
      // Managers and the owner edit the helper limit; anyone else sees the value only.
      expect(
        within(rules).queryByRole("spinbutton", { name: "Helpers per role at once" }) !== null,
      ).toBe(level >= LEVEL_MANAGE);
      if (level < LEVEL_MANAGE)
        expect(
          within(rules).getByText(/Roles are asked to run at most 10 helper sessions/),
        ).toBeVisible();
      expect(sections.queryByRole("link", { name: "Project tools" })).toBeNull();
    }
    if (scenario === "contents") {
      select("Approvals");
      expect(
        within(rules).getByText(
          legacy || "invalidRules" in row
            ? /Effective approval policy: Not available yet/
            : /No approvals configured/,
        ),
      ).toBeVisible();
      select("Ticket kinds");
      if ("invalidRules" in row)
        expect(
          within(rules).getByText(
            "Stored work rules are invalid. Ask the project owner to repair them.",
          ),
        ).toBeVisible();
      else if (legacy)
        expect(
          within(rules).getByText("Work rules are not available on this server."),
        ).toBeVisible();
      else {
        expect(within(rules).getByText("Discuss scope first")).toBeVisible();
        expect(within(rules).queryByText(/landing profile/)).toBeNull();
      }
      select("Approvals");
      expect(within(rules).queryByText(/Router:/)).toBeNull();
      select("Ownership & access");
      const readers = within(rules).queryByRole("list", { name: "Board readers" });
      if (creatorControls) expect(readers).toHaveTextContent("reader-project");
      else expect(readers).toBeNull();
      if (level >= LEVEL_MANAGE) {
        if (legacy)
          await within(rules).findByText("Shared access is not available on this server.");
        else {
          const list = await within(rules).findByRole("list", { name: "People with access" });
          expect(within(list).getByText("viewer@example.test")).toBeVisible();
          expect(within(list).getAllByText("Viewer")).toHaveLength(editing ? 2 : 1);
        }
      }
      expect(recorded.some(({ path }) => path.includes("/factory/shares"))).toBe(
        level >= LEVEL_MANAGE,
      );
    }
    if (scenario === "contents" || scenario === "controls") {
      expect(
        recorded.filter(
          ({ method, path }) =>
            method !== "GET" &&
            (path.includes("/identities") || path.includes("/factory/settings")),
        ),
      ).toEqual([]);
    }
    if (scenario === "dialogs") {
      select("Stages");
      fireEvent.click(within(rules).getByRole("button", { name: "Edit stages" }));
      const dialog = await screen.findByRole("dialog", { name: "Edit stages" });
      expect(await within(dialog).findByRole("textbox", { name: "Stage name 1" })).toHaveValue(
        "Open",
      );
      if (!creatorControls)
        act(() =>
          client.setQueryData<FactorySettings>(
            factoryKeys.settings(PROJECT_ID),
            (settings) => settings && { ...settings, permission_level: LEVEL_READ },
          ),
        );
      else fireEvent.keyDown(dialog, { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      select("Advanced");
      if (projectSettingsEditable) {
        expect(within(rules).queryByRole("combobox", { name: "Default effort" })).toBeNull();
        fireEvent.click(await within(rules).findByRole("button", { name: "Session defaults" }));
        const settings = await screen.findByRole("dialog", { name: "Project settings" });
        expect(within(settings).getByTestId("project-settings-host")).toBeVisible();
        if (!owner) {
          expect(
            await within(settings).findByText("Only the project owner can turn Factory back on."),
          ).toBeVisible();
          act(() =>
            client.setQueryData<FactorySettings>(
              factoryKeys.optIn(PROJECT_ID),
              (current) => current && { ...current, enabled: false },
            ),
          );
          const factory = within(settings).getByRole("switch", { name: "Factory" });
          await waitFor(() => {
            expect(factory).not.toBeChecked();
            expect(factory).toBeDisabled();
          });
          fireEvent.click(factory);
          expect(
            recorded.filter(
              ({ method, path }) => method === "PUT" && path === `${project}/factory`,
            ),
          ).toEqual([]);
        }
        fireEvent.keyDown(settings, { key: "Escape" });
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      } else if (creatorControls) {
        expect(within(rules).queryByRole("button", { name: "Session defaults" })).toBeNull();
        expect(screen.queryByRole("dialog", { name: "Project settings" })).toBeNull();
        for (const name of ["Host", "Agent", "Base branch", "Default permission mode"])
          expect(screen.queryByRole("combobox", { name })).toBeNull();
        expect(screen.queryByRole("textbox", { name: "Working directory" })).toBeNull();
        expect(screen.queryByRole("textbox", { name: "Repository URL" })).toBeNull();
        const effort = await within(rules).findByRole("combobox", { name: "Default effort" });
        const factory = await within(rules).findByRole("switch", { name: "Factory" });
        expect(factory).toBeChecked();
        fireEvent.pointerDown(effort, { button: 0, pointerType: "mouse" });
        fireEvent.click(await screen.findByRole("option", { name: "High" }));
        fireEvent.click(within(rules).getByRole("button", { name: "Save session defaults" }));
        await waitFor(() =>
          expect(recorded).toContainEqual(
            expect.objectContaining({
              method: "PATCH",
              path: `${project}/factory/session-defaults`,
              body: {
                model: "initial-model",
                effort: "high",
                expected: { model: "initial-model", effort: "medium" },
              },
            }),
          ),
        );
        expect(recorded.filter(({ method, path }) => method !== "GET" && path === project)).toEqual(
          [],
        );
        fireEvent.click(factory);
        await waitFor(() =>
          expect(recorded).toContainEqual({
            method: "PUT",
            path: `${project}/factory`,
            body: { enabled: false },
          }),
        );
      }
    }
    if (scenario === "paging") {
      select("Agent teams");
      await screen.findByText(/Router: helper/);
      fireEvent.click(screen.getByRole("button", { name: "Load more roles" }));
      await screen.findByText("Router: Synthetic helper");
      rolesUnavailable = true;
      fireEvent.click(screen.getByRole("button", { name: "Load more roles" }));
      const retry = await screen.findByRole("button", { name: "Retry roles" });
      expect(screen.getByText("Router: Synthetic helper")).toBeVisible();
      rolesUnavailable = false;
      fireEvent.click(retry);
      await waitFor(() => expect(retry).not.toBeInTheDocument());
      await act(() => client.invalidateQueries({ queryKey: factoryKeys.identities(PROJECT_ID) }));
      await screen.findByText("Router: helper");
      select("Ownership & access");
      expect(await within(rules).findByText("viewer@example.test")).toBeVisible();
      expect(within(rules).queryByText("second@example.test")).toBeNull();
      fireEvent.click(await within(rules).findByRole("button", { name: "Load more access" }));
      await within(rules).findByText("second@example.test");
      const people = within(within(rules).getByRole("list", { name: "People with access" }));
      expect(people.getByText("viewer@example.test")).toBeVisible();
      expect(people.getByText("second@example.test")).toBeVisible();
      expect(people.getAllByText("Viewer")).toHaveLength(2);
      for (const [segment, cursor, count] of [
        ["/identities", "next", 1],
        ["/identities", "last", 2],
        ["/factory/shares", "access-next", 1],
      ] as const) {
        const pages = recorded
          .filter(({ path }) => path.includes(segment + "?"))
          .map(({ path }) => new URL(path, "https://example.test"));
        expect(pages.every((url) => url.searchParams.get("limit") === "100")).toBe(true);
        expect(pages.filter((url) => url.searchParams.get("after") === cursor)).toHaveLength(count);
      }
      sharesUnavailable = true;
      await act(() => client.invalidateQueries({ queryKey: factorySharesKey(PROJECT_ID) }));
      const retryAccess = await within(rules).findByRole("button", { name: "Retry access" });
      expect(within(rules).queryByText("viewer@example.test")).toBeNull();
      expect(within(rules).queryByText("second@example.test")).toBeNull();
      sharesUnavailable = false;
      fireEvent.click(retryAccess);

      await within(rules).findByText("second@example.test");
    }
    if (manager && scenario === "mandate") {
      fireEvent.click(within(rules).getByRole("button", { name: "Edit mandate" }));
      const dialog = await screen.findByRole("dialog", { name: "Mandate" });
      fireEvent.change(await within(dialog).findByRole("textbox", { name: "Mandate" }), {
        target: { value: "Updated synthetic mandate" },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(await within(rules).findByText("Updated synthetic mandate")).toBeVisible();
      expect(ticketPanel().getByRole("textbox", { name: "Comment" })).toHaveValue(
        "Unsent Config draft",
      );
    }
    if (manager && scenario === "access") {
      // Config opens sharing itself; the board's toolbar has no Share button to click.
      expect(projectHeader.queryByRole("button", { name: "Share" })).toBeNull();
      select("Ownership & access");
      fireEvent.click(within(rules).getByRole("button", { name: "Share" }));
      await screen.findByTestId("factory-share-dialog");
      // Losing Manager closes it, and getting Manager back doesn't reopen it.
      const setLevel = (permission_level: number) =>
        act(() =>
          client.setQueryData<FactorySettings>(
            factoryKeys.settings(PROJECT_ID),
            (settings) => settings && { ...settings, permission_level },
          ),
        );
      setLevel(LEVEL_READ);
      await waitFor(() => expect(screen.queryByTestId("factory-share-dialog")).toBeNull());
      setLevel(LEVEL_MANAGE);
      expect(await within(rules).findByRole("button", { name: "Share" })).toBeVisible();
      expect(screen.queryByTestId("factory-share-dialog")).toBeNull();
      await within(rules).findByText("second@example.test");
      expect(ticketPanel().getByRole("textbox", { name: "Comment" })).toHaveValue(
        "Unsent Config draft",
      );
    }
    if ((scenario === "contents" && "denial" in row) || (manager && scenario === "refusal")) {
      if (manager) {
        select("Ownership & access");
        await within(rules).findByText("second@example.test");
      }
      select("Agent teams");
      await screen.findByText(/^Router:/);
      refused = true;
      await act(() =>
        client.invalidateQueries({ queryKey: factoryKeys.identities(PROJECT_ID), exact: true }),
      );
      expect(await within(rules).findByText(/Config is unavailable/)).toBeVisible();
      expect(within(rules).queryByText(mandate)).toBeNull();
      expect(within(rules).queryByText("Synthetic helper")).toBeNull();
      if (manager) expect(within(rules).queryByText("second@example.test")).toBeNull();
      const count = recorded.length;
      select("Agent teams");
      expect(await within(rules).findByText(/Config is unavailable/)).toBeVisible();
      expect(within(rules).queryByText("Synthetic helper")).toBeNull();
      select("Advanced");
      select("Mandate");
      expect(recorded.slice(count)).toEqual([]);
    } else if (scenario === "contents" && "sharesDenial" in row) {
      sharesRefused = true;
      await act(() => client.invalidateQueries({ queryKey: factorySharesKey(PROJECT_ID) }));
      expect(await within(rules).findByText(/Shared access is unavailable/)).toBeVisible();
      expect(within(rules).queryByRole("list", { name: "People with access" })).toBeNull();
      select("Mandate");
      expect(within(rules).getByText(mandate)).toBeVisible();
    }
    client.clear();
  }

  describe("owner work rules", () => {
    const project = `/v1/projects/${PROJECT_ID}`;
    const entry = "/projects/Payments?tab=rules&rules_section=kinds";
    const feature = { id: "feature", name: "Feature", start: { instructions: "" } };
    const bug = { id: "bug", name: "Bug" };
    const defaults = { format: 3, kinds: [feature, bug], approvals: [] };
    const updated = { ...feature, name: "Enhancement", start: { instructions: "Plan" } };
    const template = {
      ...defaults,
      approvals: [
        {
          id: "approved",
          name: "Technical review",

          when: [{ kinds: [], requester: "any" as const, risk: null }],
        },
      ],
    };
    const updatedBug = { ...bug, start: { instructions: "Reproduce" } };
    const updatedRules = { ...defaults, kinds: [updated, bug] };
    const savedRules = { ...defaults, kinds: [updated, updatedBug] };
    const regions = () => screen.getAllByRole("region", { name: "Ticket kinds" });

    const legalApproval: ApprovalRule = {
      id: "legal",
      name: "Legal",
      approvers: { roles: ["owner", "editor"], members: ["editor@example.com"] },
      ask_at: "start",
      when: [
        {
          requester: "external",
          risk: null,
          stages: ["review"],
          labels: [
            { key: "priority", value: "high", exclude: false },
            { key: "draft", value: null, exclude: true },
          ],
          kinds: ["bug", "feature"],
        },
      ],
    };

    it("edits one approval without changing other rules", async () => {
      const { writes, preconditions, server } = serveWorkRules(true);
      server.delegation = true;
      server.labelFilters = true;
      server.saved = {
        ...template,
        approvals: [
          {
            ...template.approvals[0],

            when: [
              { ...template.approvals[0].when[0], kinds: ["feature"], stages: ["done"] },
              { ...template.approvals[0].when[0], kinds: ["bug"] },
            ],
          },
        ],
      };
      renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
      const section = within(await screen.findByRole("region", { name: "Approvals" }));
      expect(screen.queryByRole("region", { name: "Ticket kinds" })).toBeNull();
      fireEvent.click(section.getByRole("button", { name: "Edit Technical review" }));
      expect(section.queryByRole("switch", { name: "Enabled" })).toBeNull();
      fireEvent.click(section.getByText("Cancel"));
      expect(writes()).toEqual([]);
      fireEvent.click(section.getByRole("button", { name: "Edit Technical review" }));
      expect(section.getByRole("button", { name: "Rule" })).toHaveTextContent(
        "Ask before completing",
      );
      const condition = section.getByRole("button", { name: "Edit condition 1" });
      fireEvent.click(condition);
      const selectedStageMenu = within(await screen.findByRole("dialog"));
      fireEvent.click(selectedStageMenu.getByText("Stage"));
      expect(selectedStageMenu.getByRole("button", { name: "Done" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
      fireEvent.click(selectedStageMenu.getByRole("button", { name: "Done" }));
      fireEvent.keyDown(await screen.findByRole("dialog"), { key: "Escape" });
      await waitFor(() => expect(condition).toHaveFocus());
      fireEvent.click(section.getByText("Save"));
      await section.findByRole("button", { name: "Edit Technical review" });
      expect(section.queryByText(/Paused/)).toBeNull();
      expect(writes()[0]).toMatchObject({
        work_rules: {
          approvals: [
            {
              id: "approved",

              when: [{ kinds: ["feature"], stages: [] }, { kinds: ["bug"] }],
            },
          ],
        },
      });
      expect(writes()).toHaveLength(1);
      expect(writes()[0]).toMatchObject({ work_rules: { kinds: template.kinds } });
      expect(preconditions).toEqual(['"0"']);
    });

    it("adds one approval with approvers and retries a refused save", async () => {
      const { writes, preconditions, server } = serveWorkRules(true);
      server.delegation = true;
      server.labelFilters = true;
      renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
      const section = within(await screen.findByRole("region", { name: "Approvals" }));
      fireEvent.click(section.getByText("Add approval"));
      expect(section.getByRole("heading", { name: "Approvers" })).toBeVisible();
      expect(section.getByRole("button", { name: "Remove Project owner" })).toBeVisible();
      fireEvent.change(section.getByLabelText("Approval name"), {
        target: { value: "Legal" },
      });
      fireEvent.pointerDown(section.getByRole("button", { name: "Add approver" }), {
        button: 0,
        pointerType: "mouse",
        ctrlKey: false,
      });
      const approvers = within(await screen.findByRole("menu"));
      fireEvent.click(approvers.getByRole("menuitemcheckbox", { name: "Project owner" }));
      expect(section.getByText("Save")).toBeDisabled();
      fireEvent.click(approvers.getByRole("menuitemcheckbox", { name: "Project owner" }));
      fireEvent.click(approvers.getByRole("menuitemcheckbox", { name: "Managers" }));
      fireEvent.click(approvers.getByRole("menuitemcheckbox", { name: "Editors" }));
      fireEvent.click(approvers.getByRole("menuitemcheckbox", { name: "@editor@example.com" }));
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
      fireEvent.click(section.getByRole("button", { name: "Remove Managers" }));
      expect(section.getByRole("button", { name: "Remove Editors" })).toBeVisible();
      expect(section.getByRole("button", { name: "Remove @editor@example.com" })).toBeVisible();
      const timing = section.getByRole("button", { name: "Rule" });
      expect(timing).toHaveTextContent("Ask before completing");
      fireEvent.pointerDown(timing, { button: 0, pointerType: "mouse", ctrlKey: false });
      const timingMenu = within(await screen.findByRole("menu"));
      expect(timingMenu.getAllByRole("menuitemradio")).toHaveLength(2);
      fireEvent.click(timingMenu.getByRole("menuitemradio", { name: "Ask before starting" }));
      await waitFor(() => expect(section.getByRole("button", { name: "Rule" })).toHaveFocus());
      expect(section.queryByText("Add approval")).toBeNull();
      expect(writes()).toHaveLength(0);
      server.refuse = true;
      fireEvent.click(section.getByText("Save"));
      expect(await section.findByRole("alert")).toHaveTextContent("Shorten the instructions");
      expect(section.getByLabelText("Approval name")).toHaveValue("Legal");
      server.refuse = false;
      fireEvent.click(section.getByText("Save"));
      await section.findByText("Legal");
      expect(section.getByText("Ask before starting")).toBeVisible();
      const overflow = section.getByRole("button", { name: /^\+1 approver/ });
      fireEvent.pointerUp(overflow, { pointerType: "touch" });
      expect(await screen.findByText("All approvers (3)")).toBeVisible();
      expect(screen.getByText("@editor@example.com")).toBeVisible();
      fireEvent.keyDown(overflow, { key: "Escape" });
      expect(writes()[1]).toMatchObject({
        work_rules: {
          ...template,
          approvals: [
            template.approvals[0],
            { ...legalApproval, id: "", when: [{ kinds: [], requester: "any", risk: null }] },
          ],
        },
      });
      expect(writes()).toHaveLength(2);
      expect(preconditions).toEqual(['"0"', '"0"']);
    });

    it("adds approval conditions without changing its approvers or other rules", async () => {
      const { writes, preconditions, server } = serveWorkRules(true);
      server.delegation = true;
      server.labelFilters = true;
      renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
      const section = within(await screen.findByRole("region", { name: "Approvals" }));
      fireEvent.click(section.getByText("Add approval"));
      fireEvent.change(section.getByLabelText("Approval name"), { target: { value: "Legal" } });
      fireEvent.pointerDown(section.getByRole("button", { name: "Add approver" }), {
        button: 0,
        pointerType: "mouse",
        ctrlKey: false,
      });
      const approvers = within(await screen.findByRole("menu"));
      fireEvent.click(approvers.getByRole("menuitemcheckbox", { name: "Editors" }));
      fireEvent.click(approvers.getByRole("menuitemcheckbox", { name: "@editor@example.com" }));
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
      await chooseRule(section.getByRole("button", { name: "Rule" }), "Ask before starting");
      await waitFor(() => expect(section.getByRole("button", { name: "Rule" })).toHaveFocus());
      expect(section.getByText("All tickets")).toBeVisible();
      expect(section.queryByText("Action")).toBeNull();
      fireEvent.click(section.getByRole("button", { name: "Add condition" }));
      const menu = within(await screen.findByRole("dialog"));
      fireEvent.click(menu.getByText("Bug"));
      expect(section.queryByText("All tickets")).toBeNull();
      fireEvent.click(menu.getByText("Feature"));
      fireEvent.click(menu.getByText("Stage"));
      expect(menu.queryByText("Done")).toBeNull();
      fireEvent.click(menu.getByText("Review"));
      fireEvent.click(menu.getByText("Requester"));
      fireEvent.click(menu.getByText("External requester"));
      fireEvent.click(menu.getByText("Labels"));
      fireEvent.change(menu.getByLabelText("Label name"), { target: { value: "waiting" } });
      expect(menu.getByText("Add label")).toBeDisabled();
      fireEvent.change(menu.getByLabelText("Label name"), { target: { value: "priority" } });
      fireEvent.change(menu.getByLabelText("Exact value"), { target: { value: "high" } });
      fireEvent.click(menu.getByText("Add label"));
      await chooseRule(menu.getByRole("button", { name: "Label operator" }), "Do not include");
      fireEvent.change(menu.getByLabelText("Label name"), { target: { value: "draft" } });
      fireEvent.click(menu.getByText("Add label"));
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      expect(section.getByText("priority = high")).toBeVisible();
      expect(section.getAllByText("AND")).toHaveLength(4);
      expect(section.getByText("Exclude label")).toBeVisible();
      expect(section.getByText("draft")).toBeVisible();
      await waitFor(() =>
        expect(section.getByRole("button", { name: "Edit condition 1" })).toHaveFocus(),
      );
      fireEvent.click(section.getByRole("button", { name: "Add OR group" }));
      fireEvent.click(within(await screen.findByRole("dialog")).getByText("No kind"));
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      expect(section.getByText("OR")).toBeVisible();
      fireEvent.click(section.getByRole("button", { name: "Delete condition 2" }));
      expect(section.queryByText("OR")).toBeNull();
      server.refuse = true;
      fireEvent.click(section.getByText("Save"));
      expect(await section.findByRole("alert")).toHaveTextContent("Shorten the instructions");
      expect(section.getByLabelText("Approval name")).toHaveValue("Legal");
      server.refuse = false;
      fireEvent.click(section.getByText("Save"));
      await section.findByText("Legal");
      expect(section.getByText("Stage Review")).toBeVisible();
      expect(section.getByText("Ask before starting")).toBeVisible();
      expect(section.getByText("priority = high")).toBeVisible();
      expect(writes()).toHaveLength(2);
      expect(writes()[1]).toMatchObject({
        work_rules: {
          ...template,
          approvals: [template.approvals[0], { ...legalApproval, id: "" }],
        },
      });
      expect(preconditions).toEqual(['"0"', '"0"']);
    });

    it("protects an approval draft when label filter support changes", async () => {
      const { writes, server } = serveWorkRules(true);
      server.delegation = true;
      server.labelFilters = true;
      server.saved = { ...template, approvals: [...template.approvals, legalApproval] };
      const client = renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
      const section = within(await screen.findByRole("region", { name: "Approvals" }));
      fireEvent.click(section.getByRole("button", { name: "Edit Legal" }));
      server.labelFilters = undefined;
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
      expect(await section.findByRole("alert")).toHaveTextContent("Settings changed");
      expect(section.getByText("Save")).toBeDisabled();
      expect(section.getByText("priority = high")).toBeVisible();
      server.labelFilters = true;
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
      await waitFor(() => expect(section.getByText("Save")).toBeEnabled());
      fireEvent.click(section.getByText("Cancel"));
      expect(writes()).toEqual([]);
    });

    it("confirms approval deletion without changing other rules", async () => {
      const { writes, preconditions, server } = serveWorkRules(true);
      server.delegation = true;
      server.labelFilters = true;
      server.saved = { ...template, approvals: [...template.approvals, legalApproval] };
      renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
      const section = within(await screen.findByRole("region", { name: "Approvals" }));
      fireEvent.click(section.getByRole("button", { name: "Delete Legal" }));
      fireEvent.click(section.getByText("Cancel"));
      expect(writes()).toEqual([]);
      fireEvent.click(section.getByRole("button", { name: "Delete Legal" }));
      fireEvent.click(section.getByText("Delete approval"));
      fireEvent.click(await section.findByRole("button", { name: "Delete Technical review" }));
      expect(writes()[0]).toMatchObject({
        work_rules: { ...template, approvals: [template.approvals[0]] },
      });
      fireEvent.click(section.getByText("Delete approval"));
      expect(await section.findByText("No approvals configured.")).toBeVisible();
      expect(preconditions).toEqual(['"0"', '"1"']);
      expect(writes()[1]).toEqual({ work_rules: { ...template, approvals: [] } });
      expect(writes()).toHaveLength(2);
    });

    it.each([false, true])(
      "edits current approvals and displays older policies read-only (previous contract: %s)",
      async (previousContract) => {
        const { server, writes, decisions } = serveWorkRules(true, template, previousContract);
        server.delegation = true;
        renderHome(
          true,
          `/projects/Payments?tab=rules&rules_section=approvals&ticket=${TICKET_ID}`,
        );
        const section = within(await screen.findByRole("region", { name: "Approvals" }));
        if (previousContract) {
          expect(section.getByText("Technical review")).toBeVisible();
          expect(section.getByText("Optional product")).toBeVisible();
          expect(section.getByText("Paused risk")).toBeVisible();
          expect(section.getByText("Optional", { exact: true })).toBeVisible();
          expect(section.getByText("Paused · Ask before completing")).toBeVisible();
          expect(section.getAllByText("All tickets")).toHaveLength(3);
          expect(
            section.queryByRole("button", { name: /^(Add approval|Edit |Delete |Preview)/ }),
          ).toBeNull();
          expect(
            section.getByText(
              "This server runs an older version. Update it to edit approvals here.",
            ),
          ).toBeVisible();
          fireEvent.click(screen.getByRole("link", { name: "Ticket kinds" }));
          const kinds = within(await screen.findByRole("region", { name: "Ticket kinds" }));
          expect(kinds.getByText("Feature", { exact: true })).toBeVisible();
          expect(kinds.getByText("Bug", { exact: true })).toBeVisible();
          expect(
            kinds.queryByRole("button", { name: /^(Add kind|Edit |Delete |Preview)/ }),
          ).toBeNull();
          expect(
            kinds.getByText(
              "This server runs an older version. Update it to edit ticket kinds here.",
            ),
          ).toBeVisible();
          expect(writes()).toEqual([]);
        } else {
          fireEvent.click(section.getByRole("button", { name: "Edit Technical review" }));
          fireEvent.click(section.getByRole("button", { name: "Add condition" }));
          const menu = within(await screen.findByRole("dialog"));
          expect(menu.queryByText("Labels")).toBeNull();
          expect(menu.getByText("Stage")).toBeVisible();
          fireEvent.click(menu.getByText("Bug"));
          fireEvent.click(menu.getByText("Requester"));
          fireEvent.click(menu.getByText("External requester"));
          fireEvent.click(menu.getByText("Risk"));
          await chooseRule(menu.getByRole("button", { name: "Risk label" }), "Exclude risk");
          fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
          fireEvent.click(section.getByText("Save"));
          await section.findByRole("button", { name: "Edit Technical review" });
          const saved = (writes()[0] as { work_rules: FactoryWorkRules }).work_rules.approvals;
          expect(saved?.[0].when).toMatchObject([
            { kinds: ["bug"], requester: "external", risk: false },
          ]);
          expect(saved?.[0].when[0]).not.toHaveProperty("labels");
          expect(saved?.[0]).not.toHaveProperty("key");
          expect(saved?.[0]).not.toHaveProperty("required");
          expect(saved?.[0]).not.toHaveProperty("enabled");
        }
        if (previousContract) {
          fireEvent.click(
            within(screen.getByRole("navigation", { name: "Project views" })).getByRole("link", {
              name: "Board",
            }),
          );
          const panel = await screen.findByTestId("factory-ticket-panel");
          expect(await within(panel).findByText("Previous risk approval")).toBeVisible();
          const optional = within(panel).getByText("Previous optional approval").parentElement;
          expect(optional).toHaveTextContent("Informational");
          expect(optional).not.toHaveTextContent(/Pending|Before starting|Before completing/);
          expect(within(panel).getByText("Before completing")).toBeVisible();
          fireEvent.click(
            within(panel).getByRole("button", { name: "Approve Previous risk approval" }),
          );
          expect(await within(panel).findByText("Approval recorded.")).toBeVisible();
          fireEvent.click(
            within(panel).getByRole("button", { name: "Withdraw Previous risk approval" }),
          );
          expect(await within(panel).findByText("Approval withdrawn.")).toBeVisible();
          expect(decisions()).toEqual([
            { key: "risk-ok", snapshot: "a".repeat(64) },
            { key: "risk-ok", snapshot: "b".repeat(64), withdraw: true },
          ]);
        }
      },
    );

    it("protects a draft when another save changes the approval list", async () => {
      const { server, writes } = serveWorkRules(true);
      const client = renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
      const section = within(await screen.findByRole("region", { name: "Approvals" }));
      fireEvent.click(section.getByText("Add approval"));
      fireEvent.change(section.getByLabelText("Approval name"), { target: { value: "Legal" } });
      server.revision++;
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
      expect(await section.findByRole("alert")).toHaveTextContent("Settings changed");
      expect(section.getByText("Save")).toBeDisabled();
      fireEvent.click(section.getByText("Cancel"));
      expect(section.queryByLabelText("Approval name")).toBeNull();
      expect(writes()).toEqual([]);
    });

    it.each([false, true])(
      "keeps converted owner confirmation outside the ordinary approval limit (previous limit field: %s)",
      async (previousLimitField) => {
        const { server, writes } = serveWorkRules();
        server.previousLimitField = previousLimitField;
        const confirmation = {
          ...template.approvals[0],
          id: "f".repeat(32),
          name: "Owner confirmation",
        };
        server.saved = {
          ...defaults,
          approvals: [
            confirmation,
            ...Array.from({ length: 19 }, (_, i) => ({
              ...template.approvals[0],
              id: String(i).padStart(32, "0"),
              name: `Review ${i}`,
            })),
          ],
        };
        const client = renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
        const section = within(await screen.findByRole("region", { name: "Approvals" }));
        expect(section.getAllByRole("button", { name: /^Edit / })).toHaveLength(20);
        expect(
          client.getQueryData<FactorySettings>(factoryKeys.settings(PROJECT_ID))?.approval_limits
            ?.confirmation_id,
        ).toBe(confirmation.id);
        const add = section.getByText("Add approval");
        expect(add).toBeEnabled();
        fireEvent.click(add);
        fireEvent.change(section.getByLabelText("Approval name"), {
          target: { value: "Legal" },
        });
        fireEvent.click(section.getByText("Save"));
        await section.findByText("Legal");
        const saved = (writes()[0] as { work_rules: FactoryWorkRules }).work_rules.approvals;
        expect(saved).toHaveLength(21);
        expect(saved?.[0]).toMatchObject(confirmation);
        expect(saved?.[20]).toMatchObject({ name: "Legal", id: "" });
        expect(saved?.[20]).not.toHaveProperty("approvers");
        expect(section.getByText("Add approval")).toBeDisabled();
        fireEvent.click(section.getByRole("button", { name: "Delete Owner confirmation" }));
        fireEvent.click(section.getByText("Delete approval"));
        await section.findByText("Add approval");
        expect(section.getByText("Add approval")).toBeDisabled();
      },
    );

    async function chooseRule(trigger: HTMLElement, name: string) {
      fireEvent.pointerDown(trigger, { button: 0, pointerType: "mouse", ctrlKey: false });
      fireEvent.click(await screen.findByRole("menuitemradio", { name }));
    }
    function serveWorkRules(
      unified = false,
      software: FactoryWorkRules = template,
      previousContract = false,
    ) {
      const server = {
        stages: [
          { id: "review", name: "Review" },
          { id: "done", name: "Done", is_complete: true },
        ],
        delegation: undefined as boolean | undefined,
        labelFilters: undefined as boolean | undefined,
        saved: undefined as FactoryWorkRules | undefined,
        revision: 0,
        refuse: false,
        previousLimitField: false,
        decisionCount: 0,
        recorded: false,
      };
      const preconditions: (string | null)[] = [];
      const recorded = serve({
        owned: true,
        level: LEVEL_MANAGE,
        betaAvailable: true,
        extraSettings: () => ({
          stages: { stages: server.stages },
          approval_delegation: server.delegation,
          approval_label_filters: server.labelFilters,
          work_rules:
            server.saved ??
            (previousContract
              ? {
                  format: 2,
                  kinds: [feature, bug],
                  approvals: [
                    {
                      key: "approved",
                      name: "Technical review",
                      required: true,
                      enabled: true,
                      when: [{ kinds: [], requester: "any", risk: null }],
                    },
                    {
                      key: "product-ok",
                      name: "Optional product",
                      enabled: true,
                      required: false,
                      ask_at: "start",
                      when: [{ kinds: [], requester: "any", risk: null }],
                    },
                    {
                      key: "risk-ok",
                      name: "Paused risk",
                      enabled: false,
                      required: true,
                      ask_at: "completion",
                      when: [{ kinds: [], requester: "any", risk: null }],
                    },
                  ],
                }
              : unified
                ? template
                : defaults),
          software_template: software,
          kind_slots_available: 32 - (server.saved ?? defaults).kinds.length,
          approval_limits: server.previousLimitField
            ? { ordinary: 20, confirmation_key: "f".repeat(32) }
            : { ordinary: 20, confirmation_id: "f".repeat(32) },
          work_rules_fingerprint: String(server.revision),
        }),
        override(method, path, body, _url, headers) {
          if (previousContract && path.endsWith("/sign-offs")) {
            if (method === "POST") {
              const decision = body as Record<string, unknown>;
              if (
                typeof decision.key !== "string" ||
                Object.keys(decision).some(
                  (key) => !["key", "snapshot", "withdraw", "sha"].includes(key),
                )
              ) {
                return [422, { detail: "Previous server requires key and forbids unknown fields" }];
              }
              server.decisionCount++;
              server.recorded = !decision.withdraw;
            }
            const row = {
              key: "risk-ok",
              name: "Previous risk approval",
              required: true,
              ask_at: "completion",
              applies: true,
              recorded: server.recorded,
              scope: "ticket",
              eligible: true,
              action: server.recorded ? "withdraw" : "approve",
              unavailable_reason: null,
            };
            return [
              200,
              {
                snapshot: (server.decisionCount ? "b" : "a").repeat(64),
                last_position: ticket().last_position,
                approvals: [
                  row,
                  {
                    ...row,
                    key: "a".repeat(32),
                    name: "Previous optional approval",
                    required: false,
                    ask_at: "start",
                    recorded: false,
                    action: null,
                  },
                ],
                pending: server.recorded ? [] : [row],
                stored_commits: [],
              },
            ];
          }
          if (path === project + "/factory/shares")
            return [
              200,
              {
                data: [{ user_id: "editor@example.com", level: "editor", factory_enabled: true }],
                next_cursor: null,
              },
            ];
          if (path === project)
            return [200, { config: { factory: { enabled: true, work_rules: server.saved } } }];
          if (method === "PATCH" && path === `${project}/factory/settings`) {
            const ifMatch = headers.get("If-Match");
            preconditions.push(ifMatch);
            if (server.refuse) return [422, { detail: [{ msg: "Shorten the instructions" }] }];
            if (ifMatch !== null && ifMatch !== `"${server.revision}"`)
              return [
                409,
                {
                  error: {
                    code: "conflict",
                    message: "Work rules changed elsewhere. Reload before saving.",
                  },
                },
              ];
            const { work_rules } = body as {
              work_rules:
                | FactoryWorkRules
                | { action: "add" | "remove"; value: string }
                | {
                    action: "add_kinds";
                    kinds: { name: string; start: { instructions: string } }[];
                  };
            };
            if (
              !server.delegation &&
              "approvals" in work_rules &&
              work_rules.approvals?.some((rule) => "approvers" in rule)
            )
              return [422, { detail: "Unknown approvers" }];
            const current = server.saved ?? (unified ? template : defaults);
            server.saved =
              "action" in work_rules
                ? {
                    ...current,
                    kinds:
                      work_rules.action === "add_kinds"
                        ? [
                            ...current.kinds,
                            ...work_rules.kinds.map((kind, index) => ({
                              ...kind,
                              id: "kind-" + index,
                            })),
                          ]
                        : work_rules.action === "add"
                          ? [...current.kinds, { id: "kind-generated", name: work_rules.value }]
                          : current.kinds.filter((kind) => kind.id !== work_rules.value),
                  }
                : work_rules;
            server.revision++;
            return [
              200,
              {
                enabled: true,
                beta_available: true,
                permission_level: LEVEL_MANAGE,
                stages: { stages: server.stages },
                mandate: "",
                approval_delegation: server.delegation,
                approval_label_filters: server.labelFilters,
                work_rules: server.saved,
                software_template: software,
                kind_slots_available: 32 - (server.saved ?? defaults).kinds.length,
                approval_limits: server.previousLimitField
                  ? { ordinary: 20, confirmation_key: "f".repeat(32) }
                  : { ordinary: 20, confirmation_id: "f".repeat(32) },
                work_rules_fingerprint: String(server.revision),
              },
            ];
          }
          return serveLead(method, path);
        },
      });
      const writes = () =>
        recorded.filter(({ method }) => method === "PATCH").map(({ body }) => body);
      const decisions = () =>
        recorded
          .filter(({ method, path }) => method === "POST" && path.endsWith("/sign-offs"))
          .map(({ body }) => body);
      return { server, writes, preconditions, decisions };
    }

    const productApproval = {
      ...template.approvals[0],
      id: "product-ok",
      name: "Product approval",
      when: [{ kinds: ["feature"], requester: "non_owner" as const, risk: null }],
    };

    it("starts empty and previews a software template before applying it", async () => {
      const { server, writes } = serveWorkRules(false, {
        ...template,
        approvals: [...template.approvals, productApproval],
      });
      server.saved = { format: 3, kinds: [], approvals: [] };
      const client = renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
      const section = within(await screen.findByRole("region", { name: "Approvals" }));
      fireEvent.click(
        section.getByRole("button", { name: "Preview software development template" }),
      );
      expect(section.getByText("Ticket kinds to create").parentElement).toHaveTextContent(
        "Feature",
      );
      expect(section.queryByText("Bug")).toBeNull();
      expect(section.getByText(/Feature AND Requester: Someone else/)).toBeVisible();
      expect(section.getByText(/Ask before completing · Owner or Manager/)).toBeVisible();
      fireEvent.click(section.getByRole("checkbox", { name: "Product approval" }));
      expect(section.queryByText("Ticket kinds to create")).toBeNull();
      fireEvent.click(section.getByRole("checkbox", { name: "Technical review" }));
      expect(section.getByText("Apply template")).toBeDisabled();
      server.revision++;
      await client.invalidateQueries({ queryKey: factoryKeys.settings(PROJECT_ID) });
      expect(await section.findByRole("alert")).toHaveTextContent("Settings changed");
      expect(section.queryByText("Apply template")).toBeNull();
      fireEvent.click(section.getByText("Cancel"));
      fireEvent.click(
        section.getByRole("button", { name: "Preview software development template" }),
      );
      fireEvent.click(section.getByRole("checkbox", { name: "Product approval" }));
      expect(writes()).toEqual([]);
      fireEvent.click(section.getByText("Apply template"));
      await waitFor(() =>
        expect(writes()).toEqual([
          {
            work_rules: {
              ...template,
              kinds: [],
              approvals: [
                {
                  ...template.approvals[0],
                  when: [{ ...template.approvals[0].when[0], stages: [] }],
                },
              ],
            },
          },
        ]),
      );
      expect(await section.findByRole("button", { name: "Edit Technical review" })).toBeVisible();
      expect(section.queryByRole("button", { name: /Preview software/ })).toBeNull();
    });

    it.each(["kind-generated", "bug", null])(
      "resolves the template Feature name against %s",
      async (id) => {
        const { server, writes } = serveWorkRules(false, {
          ...template,
          approvals: [productApproval],
        });
        const existing = id ? [{ id, name: "FEATURE", start: { instructions: "Keep this" } }] : [];
        server.saved = { format: 3, kinds: existing, approvals: [] };
        renderHome(true, "/projects/Payments?tab=rules&rules_section=approvals");
        const section = within(await screen.findByRole("region", { name: "Approvals" }));
        fireEvent.click(
          section.getByRole("button", { name: "Preview software development template" }),
        );
        if (id === "bug") {
          expect(section.getByText(/Rename the conflicting ticket kind/)).toBeVisible();
          expect(section.getByText("Apply template")).toBeDisabled();
          return;
        }
        if (id) expect(section.queryByText("Ticket kinds to create")).toBeNull();
        fireEvent.click(section.getByText("Apply template"));
        await waitFor(() =>
          expect(writes()[0]).toMatchObject({
            work_rules: {
              kinds: id ? existing : [feature],
              approvals: [{ when: [{ kinds: [id ?? "feature"] }] }],
            },
          }),
        );
      },
    );

    async function openEditor(kindName = "Feature") {
      const client = renderHome(true, entry);
      await screen.findByRole("button", { name: "Edit " + kindName });
      const rules = within(regions()[0]);
      const click = (name: string) => fireEvent.click(rules.getByRole("button", { name }));
      const change = (name: string, value: string) =>
        fireEvent.change(rules.getByLabelText(name), { target: { value } });
      click("Edit " + kindName);
      return { client, rules, click, change };
    }

    it("offers the template only when there are no ticket kinds", async () => {
      const { server, writes, preconditions } = serveWorkRules(true);
      server.saved = { ...template, kinds: [] };
      renderHome(true, entry);
      const kinds = within(await screen.findByRole("region", { name: "Ticket kinds" }));
      const preview = () =>
        fireEvent.click(
          kinds.getByRole("button", { name: "Preview software development template" }),
        );
      preview();
      expect(kinds.getByRole("checkbox", { name: "Feature" })).toBeChecked();
      fireEvent.click(kinds.getByText("Cancel"));
      expect(writes()).toEqual([]);
      preview();
      server.revision++;
      fireEvent.click(kinds.getByText("Apply template"));
      await kinds.findByText(/Settings changed/);
      expect(kinds.getByText("Apply template")).toBeDisabled();
      fireEvent.click(kinds.getByText("Cancel"));
      preview();
      for (const name of ["Feature", "Bug", "Design"]) {
        fireEvent.click(kinds.getByRole("checkbox", { name }));
      }
      fireEvent.click(kinds.getByText("Apply template"));
      await kinds.findByRole("heading", { name: "Performance" });
      expect(preconditions).toEqual(['"0"', '"1"']);
      expect(writes()[1]).toEqual({
        work_rules: {
          action: "add_kinds",
          kinds: [
            { name: "Performance", start: { instructions: expect.stringContaining("baseline") } },
            { name: "Documentation", start: { instructions: expect.stringContaining("examples") } },
          ],
        },
      });
      async function deleteKind(name: string) {
        expect(kinds.queryByRole("button", { name: /Preview software/ })).toBeNull();
        fireEvent.click(kinds.getByRole("button", { name: "Delete " + name }));
        fireEvent.click(await kinds.findByRole("button", { name: "Delete kind" }));
        await waitFor(() => expect(kinds.queryByRole("heading", { name })).toBeNull());
      }
      await deleteKind("Performance");
      await deleteKind("Documentation");
      expect(kinds.getByRole("button", { name: /Preview software/ })).toBeVisible();
    });

    it("discards a cancelled draft without writing settings", async () => {
      const { writes } = serveWorkRules();
      const { rules, click, change } = await openEditor();
      expect(await rules.findByRole("button", { name: "Save changes" })).toBeDisabled();
      change("Kind name", "Discard");
      click("Cancel");
      expect(writes()).toEqual([]);
      click("Edit Feature");
      expect(await rules.findByLabelText("Kind name")).toHaveValue("Feature");
    });

    it("retains refused edits and saves only work rules on retry", async () => {
      const { server, writes, preconditions } = serveWorkRules();
      server.refuse = true;
      const { rules, click, change } = await openEditor();
      await rules.findByLabelText("Kind name");
      change("Kind name", "Enhancement");
      change("Start guidance", "Plan first");
      const otherClient = renderHome(true, entry);
      await waitFor(() => expect(regions()).toHaveLength(2));
      click("Save changes");
      expect(await rules.findByRole("alert")).toHaveTextContent("Shorten the instructions");
      expect(rules.getByLabelText("Start guidance")).toHaveValue("Plan first");
      server.refuse = false;
      change("Start guidance", "Plan");
      click("Save changes");
      await rules.findByText("Changes saved");
      expect(preconditions).toEqual(['"0"', '"0"']);
      expect(writes()[1]).toEqual({ work_rules: updatedRules });
      expect(otherClient.getQueryData(factoryKeys.settings(PROJECT_ID))).toMatchObject({
        work_rules: defaults,
      });
    });

    it("retains a stale draft and preserves the registry across retry and reload", async () => {
      const { server, writes, preconditions } = serveWorkRules();
      const stale = await openEditor("Bug");
      await stale.rules.findByLabelText("Kind name");
      // Another tab saves after this editor has read the defaults.
      server.saved = updatedRules;
      server.revision++;
      stale.change("Kind name", "Defect");
      stale.click("Save changes");
      expect(await stale.rules.findByRole("alert")).toHaveTextContent(
        "Not saved: Work rules changed elsewhere. Reload before saving.",
      );
      expect(stale.rules.getByLabelText("Kind name")).toHaveValue("Defect");
      expect(server.saved).toEqual(updatedRules);
      stale.click("Cancel");
      stale.click("Edit Bug");
      await stale.rules.findByLabelText("Kind name");
      stale.change("Start guidance", "Reproduce");
      stale.click("Save changes");
      await stale.rules.findByRole("button", { name: "Edit Bug" });
      expect(server.saved).toEqual(savedRules);

      cleanup();
      stale.client.clear();
      const { rules, click, change } = await openEditor("Enhancement");
      expect(await rules.findByLabelText("Kind name")).toHaveValue("Enhancement");
      expect(rules.queryByLabelText("Owner-only filing")).toBeNull();
      click("Cancel");
      click("Add kind");
      await rules.findByLabelText("Kind name");
      click("Edit Bug");
      await waitFor(() => expect(rules.getByLabelText("Kind name")).toHaveValue("Bug"));
      click("Cancel");
      click("Add kind");
      await rules.findByLabelText("Kind name");
      expect(rules.queryByLabelText("Kind ID")).toBeNull();
      change("Kind name", "Incident");
      click("Create kind");
      await rules.findByRole("heading", { name: "Incident" });
      expect(writes()[2]).toEqual({ work_rules: { action: "add", value: "Incident" } });
      click("Delete Incident");
      fireEvent.click(await rules.findByRole("button", { name: "Delete kind" }));
      await waitFor(() => expect(rules.queryByRole("heading", { name: "Incident" })).toBeNull());
      expect(writes()[3]).toEqual({ work_rules: { action: "remove", value: "kind-generated" } });
      expect(preconditions).toEqual(['"0"', '"1"', '"2"', '"3"']);
      expect(server.saved).toEqual(savedRules);
    });
  });

  it("requires a fresh work rules read on reopen and lets the owner retry a failure", async () => {
    const settingsPath = `/v1/projects/${PROJECT_ID}/factory`;
    let fail = false;
    const recorded = serve({
      owned: true,
      level: LEVEL_MANAGE,
      betaAvailable: true,
      extraSettings: () => ({
        work_rules_fingerprint: "0",
        work_rules: { format: 3, approvals: [], kinds: [{ id: "bug", name: "Bug" }] },
      }),
      override(method, path) {
        if (fail && method === "GET" && path === settingsPath) return [503, {}];
        return serveLead(method, path);
      },
    });
    renderHome(true, "/projects/Payments?tab=rules&rules_section=kinds");
    const rules = within(await screen.findByRole("region", { name: "Ticket kinds" }));
    const reads = () =>
      recorded.filter(({ method, path }) => method === "GET" && path === settingsPath);
    const initialReads = reads().length;
    fireEvent.click(rules.getByRole("button", { name: "Edit Bug" }));
    expect(rules.getByText("Loading work rules…")).toBeVisible();
    fireEvent.click(await rules.findByRole("button", { name: "Cancel" }));
    expect(reads()).toHaveLength(initialReads + 1);
    fail = true;
    fireEvent.click(rules.getByRole("button", { name: "Edit Bug" }));
    expect(await rules.findByRole("alert")).toHaveTextContent("Couldn’t load work rules");
    expect(rules.queryByLabelText("Kind name")).toBeNull();
    expect(reads()).toHaveLength(initialReads + 2);
    fail = false;
    fireEvent.click(rules.getByRole("button", { name: "Try again" }));
    expect(await rules.findByLabelText("Kind name")).toHaveValue("Bug");
    expect(reads()).toHaveLength(initialReads + 3);
  });

  it.each(rows)("gates Config section controls by permission: %j", (row) =>
    checkRules(row, "controls"),
  );

  it.each(rows)("shows truthful Config contents and handles refused reads: %j", (row) =>
    checkRules(row, "contents"),
  );

  it.each(
    rows.filter(
      (row) =>
        row.level === LEVEL_EDIT || row.owner || ("creatorControls" in row && row.creatorControls),
    ),
  )("opens the permitted Config dialogs: %j", (row) => checkRules(row, "dialogs"));

  it("pages and retries a manager's Config roles and access", () =>
    checkRules({ level: LEVEL_MANAGE, owner: false }, "paging"));

  it("preserves a manager's comment draft through mandate edits", () =>
    checkRules({ level: LEVEL_MANAGE, owner: false }, "mandate"));

  it("preserves a manager's comment draft through access permission changes", () =>
    checkRules({ level: LEVEL_MANAGE, owner: false }, "access"));

  it("hides a manager's refused Config without rereading on navigation", () =>
    checkRules({ level: LEVEL_MANAGE, owner: false }, "refusal"));
});

it("keeps eight raw search characters outside board rendering until the existing debounce", async () => {
  const commits = vi.fn();
  boardProfiler.onRender = commits;
  const recorded = serve({
    owned: true,
    level: LEVEL_MANAGE,
    override: (_method, path) =>
      path.endsWith("/tickets/search")
        ? [
            200,
            {
              data: [
                {
                  ...ticket({ title: "Workflow search match" }),
                  match: { field: "title", snippet: "" },
                },
              ],
              next_cursor: null,
            },
          ]
        : undefined,
  });
  const client = renderHome(true);
  await screen.findByRole("link", { name: "Fix the login redirect" });
  await waitFor(() => expect(client.isFetching()).toBe(0));
  vi.useFakeTimers();
  const before = commits.mock.calls.length;
  const search = screen.getByTestId("project-board-search");
  const requestsBefore = recorded.length;
  for (const character of "workflow") {
    fireEvent.change(search, { target: { value: (search as HTMLInputElement).value + character } });
    // eslint-disable-next-line no-await-in-loop -- Each keystroke starts its own debounce window.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(25);
    });
  }
  expect(commits.mock.calls.length).toBe(before);
  expect(recorded).toHaveLength(requestsBefore);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(224);
  });
  expect(recorded).toHaveLength(requestsBefore);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(recorded.filter(({ path }) => path.includes("/tickets/search?"))).toEqual([
    expect.objectContaining({ path: `/v1/projects/${PROJECT_ID}/tickets/search?q=workflow` }),
  ]);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(
    within(screen.getByTestId("factory-ticket-search-board")).getByTestId("factory-ticket-card"),
  ).toHaveAccessibleName("Workflow search match");
  client.clear();
});

it.each([false, true])(
  "guards exact refresh requests and hidden-tab catch-up (Kind: %s)",
  async (kind) => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2030-01-01T00:00:00Z"));
    const started = Date.now();
    identity.owner = "owner@example.com";
    const log: { at: number; endpoint: string }[] = [];
    serve({
      owned: true,
      level: LEVEL_MANAGE,
      betaAvailable: true,
      extraSettings: () => ({
        ticket_filters: true,
        ticket_filter_groups: kind ? ["owner", "kind"] : ["owner"],
        ticket_action_filters: { needs: ["input", "you"], unknown_counts: true },
        ...(kind
          ? { work_rules: { format: 3, approvals: [], kinds: [{ id: "bug", name: "Defect" }] } }
          : {}),
      }),
      override: (method, path, _body, url) => {
        if (method === "GET" && (path.includes("/tickets") || path.endsWith("/read-state")))
          log.push({ at: Date.now() - started, endpoint: path.split(PROJECT_ID)[1] + url.search });
        if (kind && path.endsWith("/tickets/counts"))
          return [
            200,
            {
              group: "kind",
              lanes: [
                {
                  value: "bug",
                  stages: [
                    { id: "open", count: 1, more: false },
                    { id: "done", count: 0, more: false },
                  ],
                },
              ],
            },
          ];
        if (kind && path.endsWith("/tickets") && url.searchParams.has("kind"))
          return [
            200,
            {
              group: "kind",
              value: "bug",
              data:
                url.searchParams.get("stage_id") === "open"
                  ? [ticket({ labels: [{ key: "kind", value: "bug" }] })]
                  : [],
              next_cursor: null,
            },
          ];
        return undefined;
      },
    });
    const client = renderHome(true, kind ? "/projects/Payments?kind=bug" : "/projects/Payments");
    // Let query notifications commit between steps on both supported React versions.
    for (let elapsed = 0; elapsed < 1000; elapsed += 100) {
      // eslint-disable-next-line no-await-in-loop -- Each step lets React commit the next query.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(100);
      });
    }
    expect(screen.getByRole("link", { name: "Fix the login redirect" })).toBeInTheDocument();
    const refreshAt = log.find(({ endpoint }) => endpoint.startsWith("/tickets?"))!.at + 30_000;
    log.length = 0;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(refreshAt - (Date.now() - started) - 1);
    });
    expect(log).toEqual([]);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    const tick = [
      ...(kind ? [] : ["/read-state?stage_id=done&limit=50", "/read-state?stage_id=open&limit=50"]),
      `/tickets?stage_id=done&limit=50${kind ? "&kind=bug" : ""}`,
      `/tickets?stage_id=open&limit=50${kind ? "&kind=bug" : ""}`,
      kind ? "/tickets/counts?group=kind&value=bug" : "/tickets/summary",
    ].sort();
    expect(log.map(({ endpoint }) => endpoint).sort()).toEqual(tick);
    expect(log.every(({ at }) => at === refreshAt)).toBe(true);
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    fireEvent(document, new Event("visibilitychange"));
    log.length = 0;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(31_000);
    });
    expect(log).toEqual([]);
    visibility.mockReturnValue("visible");
    await act(async () => {
      fireEvent(document, new Event("visibilitychange"));
    });
    expect(log.map(({ endpoint }) => endpoint).sort()).toEqual(tick);
    expect(log.every(({ at }) => at === refreshAt + 31_000)).toBe(true);
    client.clear();
  },
);

it("guards filtered search outcomes and lane refresh timing", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2030-01-01T00:00:00Z"));
  const started = Date.now();
  identity.owner = "owner@example.com";
  let refreshed = false;
  const log: { at: number; endpoint: string }[] = [];
  serve({
    owned: true,
    level: LEVEL_MANAGE,
    betaAvailable: true,
    extraSettings: () => ({
      ticket_filters: true,
      ticket_filter_groups: ["owner", "kind"],
      ticket_action_filters: { needs: ["input", "you"], unknown_counts: true },
      work_rules: { format: 3, approvals: [], kinds: [{ id: "bug", name: "Defect" }] },
    }),
    override: (method, path, _body, url) => {
      if (method === "GET" && (path.includes("/tickets") || path.endsWith("/read-state")))
        log.push({ at: Date.now() - started, endpoint: path.split(PROJECT_ID)[1] + url.search });
      if (path.endsWith("/tickets/search"))
        return [
          200,
          {
            data: [
              {
                ...ticket({ title: "Filtered workflow match" }),
                match: { field: "title", snippet: "" },
              },
            ],
            next_cursor: null,
          },
        ];
      if (path.endsWith("/tickets/counts"))
        return [
          200,
          {
            group: "kind",
            lanes: [
              {
                value: "bug",
                stages: [
                  { id: "open", count: 1, more: false },
                  { id: "done", count: 0, more: false },
                ],
              },
            ],
          },
        ];
      if (path.endsWith("/tickets") && url.searchParams.has("kind"))
        return [
          200,
          {
            group: "kind",
            value: "bug",
            data:
              url.searchParams.get("stage_id") === "open"
                ? [
                    ticket({
                      title: refreshed ? "Refreshed defect" : "Fix the login redirect",
                      labels: [{ key: "kind", value: "bug" }],
                    }),
                  ]
                : [],
            next_cursor: null,
          },
        ];
      return undefined;
    },
  });
  const client = renderHome(true, "/projects/Payments?kind=bug");
  // Let query notifications commit between steps on both supported React versions.
  for (let elapsed = 0; elapsed < 1000; elapsed += 100) {
    // eslint-disable-next-line no-await-in-loop -- Each step lets React commit the next query.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
  }
  expect(screen.getByRole("link", { name: "Fix the login redirect" })).toBeInTheDocument();
  const refreshAt = log.find(({ endpoint }) => endpoint.startsWith("/tickets?"))!.at + 30_000;
  log.length = 0;
  const search = screen.getByTestId("project-board-search") as HTMLInputElement;
  for (const character of "workflow") {
    fireEvent.change(search, { target: { value: search.value + character } });
    // eslint-disable-next-line no-await-in-loop -- Each keystroke starts its own debounce window.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(25);
    });
  }
  await act(async () => {
    await vi.advanceTimersByTimeAsync(224);
  });
  expect(log).toEqual([]);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(
    log
      .map(({ at, endpoint }) => ({ at, endpoint }))
      .sort((a, b) => a.endpoint.localeCompare(b.endpoint)),
  ).toEqual([
    { at: 1425, endpoint: "/tickets/search?q=workflow" },
    { at: 1425, endpoint: "/tickets/summary?q=workflow" },
  ]);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(
    within(screen.getByTestId("factory-ticket-search-board")).getByTestId("factory-ticket-card"),
  ).toHaveAccessibleName("Filtered workflow match");
  fireEvent.change(search, { target: { value: "" } });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  log.length = 0;
  refreshed = true;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(refreshAt - 1427);
  });
  expect(log).toEqual([]);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  const tick = [
    "/tickets?stage_id=done&limit=50&kind=bug",
    "/tickets?stage_id=open&limit=50&kind=bug",
    "/tickets/counts?group=kind&value=bug",
  ].sort();
  expect(log.map(({ endpoint }) => endpoint).sort()).toEqual(tick);
  expect(log.every(({ at }) => at === refreshAt)).toBe(true);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1);
  });
  expect(screen.getByRole("link", { name: "Refreshed defect" })).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Fix the login redirect" })).not.toBeInTheDocument();
  client.clear();
});
