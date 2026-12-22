// Team journeys guard role status from loaded lists without requests, from the session's own read when no list holds it, and session replacement.
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  type QueryKey,
} from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import { SessionUpdatesProvider } from "@/hooks/SessionUpdatesProvider";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, resolveServerInfo } from "@/lib/capabilities";
import { factoryKeys, type ProjectIdentity } from "@/lib/factoryApi";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { sessionRowsPage } from "@/lib/sidebarData";
import { wireListRow } from "@/test/sessionListWire";
import { FactoryTeamPanel, useTeamAttention } from "./FactoryTeamPanel";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const LIST_KEY = ["project-sessions", "Payments"];
const REVIEWER: ProjectIdentity = {
  id: "reviewer",
  name: "Reviewer",
  is_lead: false,
  instructions: "",
  session_overrides: {},
  active_session_id: "reviewer-1",
  created_by_session_id: null,
  router: false,
  reviewer: true,
  retired: null,
};

// Only the browser transports are replaced; the update socket, cache and panel run together.
class TeamSocket {
  static OPEN = 1;
  static instances: TeamSocket[] = [];
  readyState = 0;
  onopen: (() => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  sent: { session_ids: string[] }[] = [];
  constructor() {
    TeamSocket.instances.push(this);
  }
  send(message: string) {
    this.sent.push(JSON.parse(message));
  }
  open() {
    this.readyState = TeamSocket.OPEN;
    this.onopen?.();
  }
  close() {
    this.readyState = 3;
  }
  emit(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);
  }
}

let client: QueryClient;
let members: ProjectIdentity[];
let unwatch: (() => void)[];
let sessionReads: string[];
let detail: (id: string) => Response;
let workerReads: { parent: string; limit: string | null; after: string | null }[];
let workerPage: (id: string) => Response;
const openSession = vi.fn();

beforeEach(async () => {
  vi.stubGlobal("WebSocket", TeamSocket);
  sessionReads = [];
  workerReads = [];
  workerPage = () => Response.json({ data: [], has_more: false });
  unwatch = [];
  detail = () => new Response("{}", { status: 503 });
  vi.stubGlobal("fetch", async (input: string | Request) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    if (url.pathname === "/v1/info") {
      return new Response(JSON.stringify({ features: { reduced_ui_polling: true } }));
    }
    if (url.pathname.endsWith("/identities")) {
      return new Response(JSON.stringify({ data: members, next_cursor: null }));
    }
    const children = /^\/v1\/sessions\/([^/]+)\/child_sessions$/.exec(url.pathname);
    if (children) {
      workerReads.push({
        parent: children[1],
        limit: url.searchParams.get("limit"),
        after: url.searchParams.get("after"),
      });
      return workerPage(children[1]);
    }
    const session = /^\/v1\/sessions\/([^/]+)$/.exec(url.pathname);
    if (session) {
      sessionReads.push(session[1]);
      return detail(session[1]);
    }
    return new Response(JSON.stringify({ object: "list", data: [], has_more: false }));
  });
  const info = await resolveServerInfo();
  info.features = { ...info.features, reduced_ui_polling: true };
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } },
  });
  openSession.mockReset();
  setMembers([REVIEWER]);
});

afterEach(() => {
  cleanup();
  for (const stop of unwatch) stop();
  sessionUpdatesSocket.stop();
  TeamSocket.instances = [];
  client.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function setMembers(next: ProjectIdentity[]) {
  members = next;
  client.setQueryData(factoryKeys.identities(PROJECT_ID), { data: next, next_cursor: null });
}

function watch(queryKey: QueryKey) {
  const stop = new QueryObserver(client, { queryKey }).subscribe(() => {});
  unwatch.push(stop);
  return stop;
}

function setSession(fields: Partial<Conversation>, id = "reviewer-1") {
  const observed = client.getQueryCache().find({ queryKey: LIST_KEY })?.isActive();
  client.setQueryData(LIST_KEY, {
    pages: [sessionRowsPage([wireListRow(id, fields)])],
    pageParams: [undefined],
  });
  if (!observed) watch(LIST_KEY);
}

function renderTeam() {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/projects/Payments?tool=team"]}>
        <SessionUpdatesProvider>
          <Routes>
            <Route
              path="/projects/:name"
              element={
                <FactoryTeamPanel
                  projectId={PROJECT_ID}
                  reviewerSetupNeeded={false}
                  focusOnOpen={false}
                  onClose={() => {}}
                  onEditTeam={() => {}}
                  onOpenSession={openSession}
                />
              }
            />
            <Route path="/c/:sessionId" element={<h1>Session chat</h1>} />
          </Routes>
        </SessionUpdatesProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const reviewer = () => screen.getByRole("link", { name: "Reviewer" });

function worker(id: string, fields = {}) {
  return {
    id,
    title: `T-12: ${id}`,
    tool: null,
    session_name: null,
    current_task_status: "completed",
    busy: false,
    pending_elicitations_count: 0,
    ...fields,
  };
}

it("lists workers under their own role with task, busy and needs-attention states", async () => {
  setMembers([
    REVIEWER,
    { ...REVIEWER, id: "engineer", name: "Engineer", active_session_id: "engineer-1" },
    { ...REVIEWER, id: "writer", name: "Writer", active_session_id: null },
  ]);
  workerPage = (id) =>
    Response.json({
      data:
        id === "reviewer-1"
          ? [worker("review-fix", { busy: true }), worker("review-docs")]
          : [worker("fix-login", { busy: true, pending_elicitations_count: 2 })],
      has_more: false,
    });
  renderTeam();
  const reviewers = within(await screen.findByRole("list", { name: "Reviewer workers" }));
  expect(reviewers.getByRole("link", { name: "T-12: review-fix Working" })).toHaveAttribute(
    "href",
    "/c/review-fix",
  );
  expect(reviewers.getByRole("link", { name: "T-12: review-docs Done" })).toBeInTheDocument();
  expect(reviewers.queryByText("T-12: fix-login")).not.toBeInTheDocument();
  const engineers = within(screen.getByRole("list", { name: "Engineer workers" }));
  expect(
    engineers.getByRole("link", { name: "T-12: fix-login Needs attention (2)" }),
  ).toHaveAttribute("href", "/c/fix-login");
  expect(engineers.getByText("Needs attention (2)")).toHaveAttribute("data-slot", "badge");
  expect(screen.queryByRole("list", { name: "Writer workers" })).not.toBeInTheDocument();
  expect(workerReads.map((read) => read.parent).sort()).toEqual(["engineer-1", "reviewer-1"]);
});

it("reads only one page of twenty workers and links more workers to the main session", async () => {
  workerPage = () =>
    Response.json({
      data: Array.from({ length: 20 }, (_, index) => worker(`worker-${index}`)),
      has_more: true,
      last_id: "worker-19",
    });
  renderTeam();
  const workers = within(await screen.findByRole("list", { name: "Reviewer workers" }));
  expect(workers.getAllByRole("link")).toHaveLength(21);
  expect(workers.getByRole("link", { name: /^All workers in / })).toHaveAttribute(
    "href",
    "/c/reviewer-1",
  );
  expect(workerReads).toEqual([{ parent: "reviewer-1", limit: "20", after: null }]);
});

it("fetches workers only while Team is open, without polling, and refreshes on reopening", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const rail = renderHook(() => useTeamAttention(PROJECT_ID, members), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
          {children}
        </CapabilitiesProvider>
      </QueryClientProvider>
    ),
  });
  expect(workerReads).toEqual([]);
  const panel = renderTeam();
  await waitFor(() => expect(workerReads).toHaveLength(1));
  await act(() => vi.advanceTimersByTimeAsync(120_000));
  expect(workerReads).toHaveLength(1);
  panel.unmount();
  await act(() => vi.advanceTimersByTimeAsync(120_000));
  expect(workerReads).toHaveLength(1);
  renderTeam();
  await waitFor(() => expect(workerReads).toHaveLength(2));
  rail.unmount();
});

it.each([200, 401, 403, 404])(
  "shows no workers for an empty or denied read (%s)",
  async (status) => {
    workerPage = () => Response.json({ data: [], has_more: false }, { status });
    renderTeam();
    await waitFor(() =>
      expect(client.getQueryState(["factory-team-workers", "reviewer-1"])?.status).toBe("success"),
    );
    expect(screen.queryByRole("list", { name: "Reviewer workers" })).not.toBeInTheDocument();
    expect(screen.queryByText("Couldn’t load workers.")).not.toBeInTheDocument();
  },
);

it("shows a worker read error without leaking the response body", async () => {
  workerPage = () => new Response("private diagnostic", { status: 503 });
  renderTeam();
  expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load workers.");
  expect(screen.queryByText("private diagnostic")).not.toBeInTheDocument();
  expect(screen.queryByRole("list", { name: "Reviewer workers" })).not.toBeInTheDocument();
  expect(workerReads).toHaveLength(1);
});

it("follows a listed role session through its states without any request", () => {
  setSession({ status: "running" });
  renderTeam();
  expect(reviewer()).toHaveAccessibleDescription("Running");
  expect(screen.getByText("Running")).not.toHaveAttribute("data-slot", "badge");
  expect(screen.getByText("Running")).toHaveClass("text-xs", "text-muted-foreground");
  expect(reviewer()).toHaveAttribute("title", "Open session");

  act(() => setSession({ status: "running", pending_elicitations_count: 1 }));
  expect(reviewer()).toHaveAccessibleDescription("Needs response");
  expect(screen.getByText("Needs response")).toHaveAttribute("data-slot", "badge");
  act(() => setSession({ status: "idle", pending_elicitations_count: 0 }));
  expect(reviewer()).toHaveAccessibleDescription("Idle");
  expect(screen.getByText("Idle")).not.toHaveAttribute("data-slot", "badge");
  act(() => setSession({ status: "running", blocked_on: "private permission prompt" }));
  expect(reviewer()).toHaveAccessibleDescription("Needs response");
  expect(screen.queryByText(/private permission prompt/)).not.toBeInTheDocument();
  act(() => setSession({ status: "idle", background_work_running: true }));
  expect(reviewer()).toHaveAccessibleDescription("Running in background");
  act(() => setSession({ status: "failed" }));
  expect(reviewer()).toHaveAccessibleDescription("Failed");
  expect(screen.getByText("Failed")).toHaveAttribute("data-slot", "badge");
  expect(screen.getByText("Failed")).toHaveAttribute("data-variant", "destructive");
  expect(screen.getByText("Failed")).toHaveClass("shrink-0");
  act(() => setSession({ status: "idle", labels: { "omnigent.latest_activity_error": "error" } }));
  expect(reviewer()).toHaveAccessibleDescription("Failed");
  expect(screen.getByText("Failed")).toHaveAttribute("data-variant", "destructive");
  act(() =>
    setSession({ status: "idle", labels: { "omnigent.latest_activity_error": "disconnected" } }),
  );
  expect(reviewer()).toHaveAccessibleDescription("Disconnected");
  expect(sessionReads).toEqual([]);
});

it("reads global and pinned session caches for different team roles", () => {
  setMembers([
    { ...REVIEWER, id: "orchestrator", name: "Lead", is_lead: true, active_session_id: "lead-1" },
    REVIEWER,
  ]);
  client.setQueryData(["conversations", "", false, null], {
    pages: [
      sessionRowsPage([wireListRow("lead-1", { status: "running", permission_level: null })]),
    ],
    pageParams: [undefined],
  });
  client.setQueryData(["pinned-conversations"], {
    conversations: [wireListRow("reviewer-1", { pending_elicitations_count: 2 })],
  });
  watch(["conversations", "", false, null]);
  watch(["pinned-conversations"]);
  renderTeam();
  expect(screen.getByRole("link", { name: "Lead" })).toHaveAccessibleDescription("Running");
  expect(reviewer()).toHaveAccessibleDescription("Needs response");
  expect(sessionReads).toEqual([]);
});

it("shows Unknown for a failed list or session read, and recovers when a list holds the session", async () => {
  client.setQueryData(LIST_KEY, {
    pages: [sessionRowsPage([wireListRow("reviewer-1", { status: "idle" })])],
    pageParams: [undefined],
  });
  renderTeam();
  // An inactive list snapshot isn't trusted, and the session's own read fails.
  await waitFor(() => expect(reviewer()).toHaveAccessibleDescription("Unknown"));
  expect(sessionReads).toEqual(["reviewer-1"]);
  act(() => setSession({ status: "idle" }));
  expect(reviewer()).toHaveAccessibleDescription("Idle");
  await act(async () => {
    await client
      .fetchQuery({
        queryKey: LIST_KEY,
        staleTime: 0,
        queryFn: () => Promise.reject(new Error("Session list unavailable")),
      })
      .catch(() => {});
  });
  expect(reviewer()).toHaveAccessibleDescription("Unknown");
  act(() => setSession({ status: "running" }));
  expect(reviewer()).toHaveAccessibleDescription("Running");
});

it("reads a role session that no loaded list holds, then follows live updates without polling", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  detail = (id) =>
    new Response(
      JSON.stringify({ id, created_at: 1, status: "running", blocked_on: "permission prompt" }),
    );
  const rail = renderHook(() => useTeamAttention(PROJECT_ID, members), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
          {children}
        </CapabilitiesProvider>
      </QueryClientProvider>
    ),
  });
  const panel = renderTeam();
  // The session's own read reports the terminal prompt.
  await waitFor(() => expect(reviewer()).toHaveAccessibleDescription("Needs response"));
  expect(screen.queryByText(/permission prompt/)).not.toBeInTheDocument();
  await act(async () => {
    TeamSocket.instances.at(-1)!.open();
    await vi.advanceTimersByTimeAsync(1_000);
  });
  expect(TeamSocket.instances.at(-1)!.sent.at(-1)?.session_ids).toContain("reviewer-1");

  async function emit(fields: Partial<Conversation>, type = "changed") {
    await act(async () => {
      TeamSocket.instances.at(-1)!.emit({ type, items: [wireListRow("reviewer-1", fields)] });
      // Query updates reach components on the next timer tick.
      await vi.advanceTimersByTimeAsync(0);
    });
  }
  await emit({ status: "running", blocked_on: null }, "snapshot");
  expect(reviewer()).toHaveAccessibleDescription("Running");
  await emit({ status: "idle", background_work_running: true });
  expect(reviewer()).toHaveAccessibleDescription("Running in background");
  await emit({ status: "idle" });
  expect(reviewer()).toHaveAccessibleDescription("Idle");

  await act(async () => {
    await vi.advanceTimersByTimeAsync(120_000);
  });
  await emit({ pending_elicitations_count: 1 });
  expect(rail.result.current).toBe(true);
  panel.unmount();
  // Another viewer answers after the watch ends. The retained row never gets that update.
  detail = (id) => Response.json({ id, created_at: 1, status: "idle" });
  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(client.getQueryData(["conversation-backfill", "reviewer-1"])).toMatchObject({
    pending_elicitations_count: 1,
  });
  expect(rail.result.current).toBe(false);
  expect(sessionReads).toEqual(["reviewer-1"]);
});

it("shows Unknown when the session's own read finds no session", async () => {
  detail = () => new Response("{}", { status: 404 });
  renderTeam();
  await waitFor(() => expect(reviewer()).toHaveAccessibleDescription("Unknown"));
});

it("rebinds the status and session link when a role gets a replacement session, with keyboard navigation", async () => {
  setSession({ status: "running", pending_elicitations_count: 1 });
  detail = (id) => new Response(JSON.stringify({ id, created_at: 1, status: "idle" }));
  renderTeam();
  expect(reviewer()).toHaveAccessibleDescription("Needs response");
  act(() => setMembers([{ ...REVIEWER, active_session_id: "reviewer-2" }]));
  await waitFor(() => expect(reviewer()).toHaveAttribute("href", "/c/reviewer-2"));
  await waitFor(() => expect(reviewer()).toHaveAccessibleDescription("Idle"));
  expect(sessionReads).toEqual(["reviewer-2"]);
  reviewer().focus();
  await userEvent.keyboard("{Enter}");
  expect(openSession).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({ id: "reviewer", active_session_id: "reviewer-2" }),
  );
  expect(screen.queryByRole("heading", { name: "Session chat" })).toBeNull();
});
