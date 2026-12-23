// Team journeys guard role status from loaded lists without requests, from the session's own read when no list holds it, and session replacement.
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  type QueryKey,
} from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, waitFor } from "@testing-library/react";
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
import { WIRE_STREAMED_ROW, wireListRow } from "@/test/sessionListWire";
import { FactoryTeamPanel, useTeamAttention } from "./FactoryTeamPanel";
import { useSidebarSharedTeamSessions } from "./useFactorySessionRole";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const LIST_KEY = ["project-sessions", "Payments", "updated_at", false];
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
const openSession = vi.fn();

beforeEach(async () => {
  vi.stubGlobal("WebSocket", TeamSocket);
  sessionReads = [];
  unwatch = [];
  detail = () => new Response("{}", { status: 503 });
  vi.stubGlobal("fetch", async (input: string | Request) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    if (url.pathname === "/v1/info") {
      return new Response(JSON.stringify({ features: { reduced_ui_polling: true } }));
    }
    if (url.pathname === "/v1/hosts") return Response.json({ hosts: [] });
    if (url.pathname.endsWith("/identities")) {
      return new Response(JSON.stringify({ data: members, next_cursor: null }));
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
  await userEvent.click(screen.getByRole("button", { name: "Overview" }));
  const overview = screen.getByRole("button", { name: "Reviewer" });
  expect(overview).toHaveAccessibleDescription(/Status: Running$/);
  await emit({ status: "idle", background_work_running: true });
  expect(overview).toHaveAccessibleDescription(/Status: Running in background$/);
  await emit({ status: "idle" });
  expect(overview).toHaveAccessibleDescription(/Status: Idle$/);
  await userEvent.click(screen.getByRole("button", { name: "List" }));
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

it.each(["codex", null])(
  "keeps Overview harness %s normalized with the sidebar expanded, then stays live when collapsed",
  async (harness) => {
    const harnessLabel = harness ?? "Unknown";
    setMembers([
      {
        ...REVIEWER,
        active_session: {
          id: "reviewer-1",
          title: "Review",
          state: "idle",
          pending_elicitations_count: 0,
          blocked_on: null,
          updated_at: 1,
          harness,
          model: "review-model",
          host_id: null,
          is_sandbox: true,
          sandbox_status: "starting",
          harness_uses_agent_default: harness !== null,
          model_uses_agent_default: true,
        },
      },
    ]);
    setSession({ status: "idle" });
    const sidebar = renderHook(
      ({ expanded }) => useSidebarSharedTeamSessions(PROJECT_ID, expanded, "owner@example.test"),
      {
        initialProps: { expanded: true },
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>
            <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
              {children}
            </CapabilitiesProvider>
          </QueryClientProvider>
        ),
      },
    );
    renderTeam();
    expect(screen.getByRole("button", { name: "List", pressed: true })).toBeInTheDocument();
    expect(reviewer()).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Overview" }));
    expect(screen.getByRole("button", { name: "Overview", pressed: true })).toBeInTheDocument();
    const overviewRole = () => screen.getByRole("button", { name: "Reviewer" });
    expect(overviewRole()).toHaveAccessibleDescription(
      `Harness: ${harnessLabel}. Model: review-model. Environment: Sandbox (starting). Status: Idle`,
    );
    await waitFor(() => expect(TeamSocket.instances.length).toBeGreaterThan(0));
    act(() => TeamSocket.instances.at(-1)!.open());
    const applyStatusFrame = async (
      type: "snapshot" | "changed",
      fields: Partial<Conversation>,
    ) => {
      act(() => {
        TeamSocket.instances.at(-1)!.emit({
          type,
          items: [
            {
              ...WIRE_STREAMED_ROW,
              id: "reviewer-1",
              harness: "codex",
              host_id: "unlisted-sandbox",
              updated_at: 2,
              ...fields,
            },
          ],
        });
      });
    };
    await applyStatusFrame("snapshot", { status: "idle", harness: "auto", host_id: null });
    await waitFor(() =>
      expect(client.getQueryData(factoryKeys.identities(PROJECT_ID))).toMatchObject({
        data: [{ active_session: { updated_at: 2 } }],
      }),
    );
    expect(overviewRole()).toHaveTextContent(harnessLabel);
    expect(overviewRole()).not.toHaveTextContent("auto");
    expect(overviewRole()).toHaveAccessibleDescription(
      `Harness: ${harnessLabel}. Model: review-model. Environment: Sandbox (starting). Status: Idle`,
    );
    expect(client.getQueryData(factoryKeys.identities(PROJECT_ID))).toMatchObject({
      data: [{ active_session: { harness } }],
    });
    // An explicit null clears the harness, while automatic routing preserves it.
    await applyStatusFrame("changed", {
      status: "idle",
      harness: null,
      host_id: null,
      updated_at: 3,
    });
    await waitFor(() =>
      expect(overviewRole()).toHaveAccessibleDescription(
        `Harness: ${harness === null ? "Unknown" : "Agent default"}. Model: review-model. Environment: Sandbox (starting). Status: Idle`,
      ),
    );
    expect(client.getQueryData(factoryKeys.identities(PROJECT_ID))).toMatchObject({
      data: [{ active_session: { harness: null, updated_at: 3 } }],
    });
    await applyStatusFrame("changed", { status: "idle", harness, host_id: null, updated_at: 4 });
    await waitFor(() =>
      expect(overviewRole()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel}. Model: review-model. Environment: Sandbox (starting). Status: Idle`,
      ),
    );
    // A collapsed shared folder has no roster watcher and this reader owns no role sessions.
    sidebar.rerender({ expanded: false });
    await applyStatusFrame("snapshot", { status: "running" });
    await waitFor(() =>
      expect(overviewRole()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel}. Model: review-model. Environment: Sandbox. Status: Running`,
      ),
    );
    expect(overviewRole()).not.toHaveTextContent("Sandbox (starting)");
    await applyStatusFrame("changed", { status: "idle", background_work_running: true });
    await waitFor(() =>
      expect(overviewRole()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel}. Model: review-model. Environment: Sandbox. Status: Running in background`,
      ),
    );
    await userEvent.click(screen.getByRole("button", { name: "List" }));
    expect(reviewer()).toHaveAccessibleDescription("Running in background");
    await userEvent.click(screen.getByRole("button", { name: "Overview" }));
    await applyStatusFrame("changed", { status: "idle" });
    await waitFor(() =>
      expect(overviewRole()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel}. Model: review-model. Environment: Sandbox. Status: Idle`,
      ),
    );
    // The unchanged roster proves live status does not depend on its projection.
    expect(client.getQueryData(factoryKeys.identities(PROJECT_ID))).toMatchObject({
      data: [{ active_session: { state: "idle", host_id: null, sandbox_status: "starting" } }],
    });
    expect(screen.queryByRole("list", { name: "Team members" })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "List" }));
    expect(reviewer()).toHaveAccessibleDescription("Idle");
    expect(screen.queryByRole("list", { name: "Team overview" })).not.toBeInTheDocument();
    expect(sessionReads).toEqual([]);
    sidebar.unmount();
  },
);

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
