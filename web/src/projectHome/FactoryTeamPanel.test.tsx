// Team journeys guard role status from loaded lists without requests, from the session's own read when no list holds it, and session replacement.
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  type QueryKey,
} from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState, type MouseEventHandler } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import { SessionUpdatesProvider } from "@/hooks/SessionUpdatesProvider";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, resolveServerInfo } from "@/lib/capabilities";
import { factoryKeys, type IdentityPage, type ProjectIdentity } from "@/lib/factoryApi";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { sessionRowsPage } from "@/lib/sidebarData";
import { WIRE_STREAMED_ROW, wireListRow } from "@/test/sessionListWire";
import { FactoryTeamPanel, useTeamAttention } from "./FactoryTeamPanel";
import { useSidebarSharedTeamSessions } from "./useFactorySessionRole";
import { TooltipProvider } from "@/components/ui/tooltip";
import { getCurrentUserId, resolveIdentity } from "@/lib/identity";
import { initChatStore, useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";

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
const LEAD: ProjectIdentity = {
  ...REVIEWER,
  id: "orchestrator",
  name: "Lead",
  is_lead: true,
  active_session_id: null,
};
const WRITER: ProjectIdentity = {
  ...REVIEWER,
  id: "writer",
  name: "Writer",
  active_session_id: null,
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
let hostReads: string[];
let rosterReads: string[];
let rosterResponse: Promise<Response> | undefined;
let detail: (id: string, init?: RequestInit) => Response | Promise<Response>;
let sessionStream: (() => Response) | undefined;

beforeEach(async () => {
  vi.stubGlobal("WebSocket", TeamSocket);
  sessionReads = [];
  hostReads = [];
  rosterReads = [];
  rosterResponse = undefined;
  sessionStream = undefined;
  unwatch = [];
  detail = () => new Response("{}", { status: 503 });
  vi.stubGlobal("fetch", async (input: string | Request, init?: RequestInit) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    if (url.pathname === "/v1/me") return Response.json({ user_id: "viewer@example.test" });
    if (url.pathname === "/v1/info") {
      return new Response(JSON.stringify({ features: { reduced_ui_polling: true } }));
    }
    if (url.pathname === "/v1/hosts") {
      hostReads.push(url.pathname);
      return Response.json({ hosts: [] });
    }
    if (url.pathname.endsWith("/identities")) {
      rosterReads.push(url.pathname);
      return rosterResponse ?? new Response(JSON.stringify({ data: members, next_cursor: null }));
    }
    if (url.pathname.endsWith("/stream") && sessionStream) return sessionStream();
    const session = /^\/v1\/sessions\/([^/]+)$/.exec(url.pathname);
    if (session) {
      sessionReads.push(session[1]);
      return detail(session[1], init);
    }
    return new Response(JSON.stringify({ object: "list", data: [], has_more: false }));
  });
  const info = await resolveServerInfo();
  info.features = { ...info.features, reduced_ui_polling: true };
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } },
  });
  setMembers([REVIEWER]);
});

afterEach(() => {
  cleanup();
  conversationRegistry.clear();
  for (const stop of unwatch) stop();
  sessionUpdatesSocket.stop();
  TeamSocket.instances = [];
  client.clear();
  localStorage.clear();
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

function TeamFrame({ onClick }: { onClick?: MouseEventHandler<HTMLDivElement> }) {
  const [session, setOpenSession] = useState<ProjectIdentity | null>(null);
  return (
    <div onClick={onClick}>
      <FactoryTeamPanel
        projectId={PROJECT_ID}
        reviewerSetupNeeded={false}
        focusOnOpen={false}
        onClose={() => {}}
        onEditTeam={() => {}}
        onOpenSession={setOpenSession}
      />
      {session && (
        <aside aria-label="Role session">
          <h1>Session chat</h1>
          <output>{session.active_session_id}</output>
        </aside>
      )}
    </div>
  );
}

function renderTeam(factoryOn = false, onClick?: MouseEventHandler<HTMLDivElement>) {
  return render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: factoryOn }}>
        <TooltipProvider delayDuration={0}>
          <MemoryRouter initialEntries={["/projects/Payments?tool=team"]}>
            <SessionUpdatesProvider>
              <Routes>
                <Route path="/projects/:name" element={<TeamFrame onClick={onClick} />} />
                <Route path="/c/:sessionId" element={<h1>Full session chat</h1>} />
              </Routes>
            </SessionUpdatesProvider>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

const reviewer = () => screen.getByRole("link", { name: "Reviewer" });

it("shows no pin controls or pin preference reads while Factory is off", async () => {
  const reads = vi.spyOn(Storage.prototype, "getItem");
  setMembers([LEAD, REVIEWER]);
  setSession({ status: "idle" });
  renderTeam();
  await act(async () => {
    await resolveIdentity();
  });
  expect(getCurrentUserId()).toBe("viewer@example.test");
  expect(reviewer()).toBeVisible();
  expect(within(reviewer()).queryByTestId("session-row-meta")).toBeNull();
  expect(reviewer()).not.toHaveClass("pointer-coarse:pr-9");
  expect(screen.getByText("Idle")).toBeVisible();
  expect(screen.queryByTestId("session-state-badge")).toBeNull();
  expect(screen.getByText("No session").closest("button")).not.toHaveClass("pointer-coarse:pr-9");
  expect(screen.queryByRole("button", { name: /pin Reviewer/i })).toBeNull();
  expect(reads.mock.calls.filter(([key]) => key.startsWith("omnigent:factory-role-pins:"))).toEqual(
    [],
  );
  expect(hostReads).toEqual([]);
  reads.mockRestore();
});

it("keeps focus on the same role pin after keyboard moves into and out of Pinned", async () => {
  setMembers([LEAD, REVIEWER, WRITER]);
  setSession({ status: "idle" });
  const synchronousMoves: { pressed: string | null; focused: boolean; pinned: boolean }[] = [];
  renderTeam(true, (event) => {
    const button = (event.target as Element).closest('button[aria-label="Pin Reviewer"]');
    if (!button) return;
    const rows = [...screen.getByRole("list", { name: "Team members" }).children];
    const otherHeading = screen.getByRole("heading", { name: "Other roles" }).closest("li")!;
    // The ancestor handler runs before React finishes the click's event batch.
    synchronousMoves.push({
      pressed: button.getAttribute("aria-pressed"),
      focused: document.activeElement === button,
      pinned: rows.indexOf(button.closest("li")!) < rows.indexOf(otherHeading),
    });
  });
  const pin = screen.getByRole("button", { name: "Pin Reviewer" });
  await waitFor(() => expect(pin).toBeEnabled());
  const leadPin = screen.getByRole("button", { name: "Pin Lead" });
  const pinnedHeading = screen.getByRole("heading", { name: "Pinned" }).closest("li")!;
  expect(pinnedHeading.nextElementSibling).toContainElement(leadPin);
  expect(
    screen.getByRole("heading", { name: "Other roles" }).closest("li")!.nextElementSibling,
  ).toContainElement(pin);
  expect(pin).toHaveAttribute("aria-pressed", "false");
  for (const button of [pin, leadPin]) {
    expect(button).not.toHaveClass("bg-background", "hover:bg-muted", "dark:hover:bg-muted/50");
    expect(button).toHaveClass(
      "bg-transparent",
      "hover:bg-transparent",
      "dark:hover:bg-transparent",
    );
    expect(button).toHaveClass("pointer-coarse:opacity-100");
  }
  expect(leadPin).toHaveClass("text-foreground");
  expect(reviewer()).toHaveClass("pointer-coarse:pr-9");
  expect(screen.getByRole("button", { name: "Lead" })).toHaveClass("pointer-coarse:pr-9");
  expect(within(reviewer()).getByText("Idle")).toHaveClass("sr-only");
  for (const status of screen.getAllByText("No session")) {
    expect(status).toHaveClass("sr-only");
  }
  expect(screen.getByRole("button", { name: "Lead" })).toHaveAccessibleDescription("No session");
  for (const status of [reviewer().lastElementChild]) {
    expect(status).toHaveClass(
      "pointer-fine:group-hover/team-member:opacity-0",
      "pointer-fine:group-has-[:focus-visible]/team-member:opacity-0",
    );
  }
  await userEvent.hover(pin);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Pin to sidebar");
  await userEvent.unhover(pin);
  act(() => reviewer().focus());
  await userEvent.tab();
  expect(pin).toHaveFocus();
  await userEvent.keyboard("{Enter}");
  expect(synchronousMoves).toEqual([{ pressed: "true", focused: true, pinned: true }]);
  expect(screen.queryByRole("complementary", { name: "Role session" })).toBeNull();
  expect(screen.queryByRole("heading", { name: "Full session chat" })).toBeNull();
  expect(screen.getByRole("button", { name: "Pin Reviewer" })).toBe(pin);
  expect(pin).toHaveFocus();
  expect(pin).toHaveAccessibleName("Pin Reviewer");
  expect(pin).toHaveAttribute("aria-pressed", "true");
  expect(pinnedHeading.nextElementSibling!.nextElementSibling).toContainElement(pin);
  await userEvent.unhover(pin);
  await userEvent.hover(pin);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Unpin from sidebar");
  await userEvent.keyboard(" ");
  expect(synchronousMoves).toEqual([
    { pressed: "true", focused: true, pinned: true },
    { pressed: "false", focused: true, pinned: false },
  ]);
  expect(screen.queryByRole("complementary", { name: "Role session" })).toBeNull();
  expect(screen.queryByRole("heading", { name: "Full session chat" })).toBeNull();
  expect(screen.getByRole("button", { name: "Pin Reviewer" })).toBe(pin);
  expect(pin).toHaveFocus();
  expect(pin).toHaveAttribute("aria-pressed", "false");
  expect(
    screen.getByRole("heading", { name: "Other roles" }).closest("li")!.nextElementSibling,
  ).toContainElement(pin);
  await userEvent.click(leadPin);
  expect(screen.queryByRole("heading", { name: "Pinned" })).toBeNull();
  expect(reviewer()).toHaveAccessibleDescription("Harness: Wire Agent. Environment: Unknown. Idle");
  expect(screen.queryByRole("complementary", { name: "Role session" })).toBeNull();
  act(() => reviewer().focus());
  await userEvent.keyboard("{Enter}");
  expect(screen.getByRole("complementary", { name: "Role session" })).toHaveTextContent(
    "reviewer-1",
  );
  expect(screen.getByRole("list", { name: "Team members" })).toBeVisible();
  await userEvent.click(pin);
  const restoredPin = screen.getByRole("button", { name: "Pin Reviewer" });
  expect(restoredPin).toHaveAttribute("aria-pressed", "true");
  expect(
    screen.getByRole("heading", { name: "Pinned" }).closest("li")!.nextElementSibling,
  ).toContainElement(restoredPin);
  expect(reviewer()).toHaveAccessibleDescription("Harness: Wire Agent. Environment: Unknown. Idle");
});

it("follows a listed role session through its states without any request", () => {
  setSession({ status: "running" });
  renderTeam(true);
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Wire Agent. Environment: Unknown. Running",
  );
  expect(within(reviewer()).getByText("Running")).toHaveClass("sr-only");
  expect(within(reviewer()).getByText("Running")).not.toHaveAttribute("data-slot", "badge");
  expect(within(reviewer()).getByTestId("running-dot")).toHaveClass("size-3");
  expect(within(reviewer()).getByRole("img", { name: "Session running" })).toBeVisible();
  expect(reviewer()).toHaveAttribute("title", "Open session");

  act(() => setSession({ status: "running", pending_elicitations_count: 1 }));
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Wire Agent. Environment: Unknown. Needs response",
  );
  expect(
    within(screen.getByTestId("session-state-badge")).getByText("Needs response"),
  ).toHaveAttribute("data-slot", "badge");
  expect(within(reviewer()).getByRole("img", { name: "1 approval prompt waiting" })).toBeVisible();
  expect(screen.getByTestId("session-state-badge").parentElement).toHaveClass(
    "shrink-0",
    "pointer-fine:group-hover/team-member:opacity-0",
    "pointer-fine:group-has-[:focus-visible]/team-member:opacity-0",
  );
  act(() => setSession({ status: "idle", pending_elicitations_count: 0 }));
  expect(reviewer()).toHaveAccessibleDescription("Harness: Wire Agent. Environment: Unknown. Idle");
  expect(within(reviewer()).getByText("Idle")).toHaveClass("sr-only");
  expect(within(reviewer()).getByText("Idle")).not.toHaveAttribute("data-slot", "badge");
  expect(screen.queryByTestId("session-state-badge")).toBeNull();
  expect(screen.queryByTestId("running-dot")).toBeNull();
  act(() => setSession({ status: "running", blocked_on: "private permission prompt" }));
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Wire Agent. Environment: Unknown. Needs response",
  );
  expect(screen.queryByText(/private permission prompt/)).not.toBeInTheDocument();
  act(() => setSession({ status: "idle", background_work_running: true }));
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Wire Agent. Environment: Unknown. Running in background",
  );
  expect(within(reviewer()).getByText("Running in background")).toHaveClass("sr-only");
  expect(within(reviewer()).getByTestId("running-dot")).toHaveClass("size-3");
  act(() => setSession({ status: "failed" }));
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Wire Agent. Environment: Unknown. Failed",
  );
  expect(within(reviewer()).getByText("Failed")).toHaveClass("sr-only");
  expect(within(reviewer()).getByRole("img", { name: "Latest message is an error" })).toBeVisible();
  expect(
    within(reviewer())
      .getByRole("img", { name: "Latest message is an error" })
      .querySelector("svg"),
  ).toHaveClass("shrink-0", "text-destructive");
  expect(screen.getByTestId("session-state-badge").parentElement).toHaveClass(
    "shrink-0",
    "pointer-fine:group-hover/team-member:opacity-0",
    "pointer-fine:group-has-[:focus-visible]/team-member:opacity-0",
  );
  act(() => setSession({ status: "idle", labels: { "omnigent.latest_activity_error": "error" } }));
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Wire Agent. Environment: Unknown. Failed",
  );
  expect(within(reviewer()).getByRole("img", { name: "Latest message is an error" })).toBeVisible();
  expect(
    within(reviewer())
      .getByRole("img", { name: "Latest message is an error" })
      .querySelector("svg"),
  ).toHaveClass("shrink-0", "text-destructive");
  act(() =>
    setSession({ status: "idle", labels: { "omnigent.latest_activity_error": "disconnected" } }),
  );
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Wire Agent. Environment: Unknown. Disconnected",
  );
  expect(within(reviewer()).getByText("Disconnected")).toHaveClass("sr-only");
  expect(within(reviewer()).getByRole("img", { name: "Host disconnected" })).toBeVisible();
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
  expect(screen.getByRole("link", { name: "Lead" })).toHaveAccessibleDescription(
    "Running Wire Agent",
  );
  expect(reviewer()).toHaveAccessibleDescription("Needs response Wire Agent");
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
  expect(reviewer()).toHaveAccessibleDescription("Idle Wire Agent");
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
  expect(reviewer()).toHaveAccessibleDescription("Running Wire Agent");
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
  expect(reviewer()).toHaveAccessibleDescription("Running Wire Agent");
  await emit({ status: "idle", background_work_running: true });
  expect(reviewer()).toHaveAccessibleDescription("Running in background Wire Agent");
  await emit({ status: "idle" });
  expect(reviewer()).toHaveAccessibleDescription("Idle Wire Agent");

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
  "keeps row harness %s normalized with the sidebar expanded, then stays live when collapsed",
  async (harness) => {
    const harnessLabel = harness ? "Codex" : "Unknown";
    client.setQueryData(
      ["hosts", { includeSandbox: true }],
      [{ host_id: "bound-sandbox", name: "Build host", sandbox_provider: null, status: "online" }],
    );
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
    renderTeam(true);
    expect(screen.queryByRole("group", { name: "Team view" })).not.toBeInTheDocument();
    const roleRow = reviewer;
    expect(roleRow()).toHaveAccessibleDescription(
      `Harness: ${harnessLabel} · review-model. Environment: Sandbox (starting). Idle`,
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
    expect(roleRow()).toHaveTextContent(harnessLabel);
    expect(roleRow()).not.toHaveTextContent("auto");
    expect(roleRow()).toHaveAccessibleDescription(
      `Harness: ${harnessLabel} · review-model. Environment: Sandbox (starting). Idle`,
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
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: ${harness === null ? "Unknown" : "Agent default"} · review-model. Environment: Sandbox (starting). Idle`,
      ),
    );
    expect(client.getQueryData(factoryKeys.identities(PROJECT_ID))).toMatchObject({
      data: [{ active_session: { harness: null, updated_at: 3 } }],
    });
    await applyStatusFrame("changed", { status: "idle", harness, host_id: null, updated_at: 4 });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel} · review-model. Environment: Sandbox (starting). Idle`,
      ),
    );
    await applyStatusFrame("changed", {
      status: "failed",
      harness,
      host_id: null,
      labels: { "omnigent.startup": "failed" },
      updated_at: 5,
    });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel} · review-model. Environment: Sandbox (failed). Failed`,
      ),
    );
    expect(
      within(roleRow()).getByRole("img", { name: "Environment: Sandbox (failed)" }),
    ).toBeInTheDocument();
    // A retry resets the startup label, and the live row wins over a roster that saw the failure.
    setMembers(
      members.map((member) =>
        member.active_session
          ? { ...member, active_session: { ...member.active_session, sandbox_status: "failed" } }
          : member,
      ),
    );
    await applyStatusFrame("changed", {
      status: "idle",
      harness,
      host_id: null,
      labels: { "omnigent.startup": "pending" },
      updated_at: 6,
    });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel} · review-model. Environment: Sandbox (starting). Idle`,
      ),
    );
    await applyStatusFrame("changed", {
      status: "running",
      harness,
      host_id: "bound-sandbox",
      labels: { "omnigent.startup": "failed" },
      updated_at: 7,
    });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel} · review-model. Environment: Build host. Running`,
      ),
    );
    // A refreshed roster no longer has a startup status once the sandbox is bound.
    act(() =>
      setMembers(
        members.map((member) =>
          member.active_session
            ? {
                ...member,
                active_session: {
                  ...member.active_session,
                  host_id: "bound-sandbox",
                  sandbox_status: null,
                },
              }
            : member,
        ),
      ),
    );
    const previousHostReads = hostReads.length;
    const previousRosterReads = rosterReads.length;
    // A collapsed shared folder has no roster watcher and this reader owns no role sessions.
    sidebar.rerender({ expanded: false });
    await applyStatusFrame("changed", {
      status: "failed",
      harness,
      host_id: null,
      labels: { "omnigent.startup": "failed" },
      updated_at: 8,
    });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel} · review-model. Environment: Sandbox (failed). Failed`,
      ),
    );
    expect(
      within(roleRow()).getByRole("img", { name: "Environment: Sandbox (failed)" }),
    ).toBeInTheDocument();
    expect(roleRow()).not.toHaveTextContent("Build host");
    await applyStatusFrame("changed", {
      status: "idle",
      harness,
      host_id: null,
      labels: { "omnigent.startup": "pending" },
      updated_at: 9,
    });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: ${harnessLabel} · review-model. Environment: Sandbox (starting). Idle`,
      ),
    );
    expect(
      within(roleRow()).getByRole("img", { name: "Environment: Sandbox (starting)" }),
    ).toBeInTheDocument();
    expect(roleRow()).not.toHaveTextContent("Build host");
    await applyStatusFrame("snapshot", { status: "running" });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: Codex · review-model. Environment: Sandbox. Running`,
      ),
    );
    expect(roleRow()).not.toHaveTextContent("Sandbox (starting)");
    await applyStatusFrame("changed", { status: "idle", background_work_running: true });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: Codex · review-model. Environment: Sandbox. Running in background`,
      ),
    );
    expect(reviewer()).toHaveAccessibleDescription(/Running in background$/);
    await applyStatusFrame("changed", { status: "idle" });
    await waitFor(() =>
      expect(roleRow()).toHaveAccessibleDescription(
        `Harness: Codex · review-model. Environment: Sandbox. Idle`,
      ),
    );
    // The frozen roster retains its old binding while the row follows live updates.
    expect(client.getQueryData(factoryKeys.identities(PROJECT_ID))).toMatchObject({
      data: [{ active_session: { host_id: "bound-sandbox", sandbox_status: null } }],
    });
    expect(screen.getByRole("list", { name: "Team members" })).toBeInTheDocument();
    expect(reviewer()).toHaveAccessibleDescription(/Idle$/);
    expect(screen.queryByRole("list", { name: "Team overview" })).not.toBeInTheDocument();
    expect(sessionReads).toEqual([]);
    expect(hostReads).toHaveLength(previousHostReads);
    expect(rosterReads).toHaveLength(previousRosterReads);
    sidebar.unmount();
  },
);

it("rebinds the status and session link when a role gets a replacement session, with keyboard navigation", async () => {
  setSession({ status: "running", pending_elicitations_count: 1 });
  detail = (id) => new Response(JSON.stringify({ id, created_at: 1, status: "idle" }));
  renderTeam();
  expect(reviewer()).toHaveAccessibleDescription("Needs response Wire Agent");
  act(() => setMembers([{ ...REVIEWER, active_session_id: "reviewer-2" }]));
  await waitFor(() => expect(reviewer()).toHaveAttribute("href", "/c/reviewer-2"));
  await waitFor(() => expect(reviewer()).toHaveAccessibleDescription("Idle"));
  expect(sessionReads).toEqual(["reviewer-2"]);
});

it("shows accessible harness and environment icons on role rows, with no line for absent sessions", async () => {
  const user = userEvent.setup();
  client.setQueryData(
    ["hosts", { includeSandbox: true }],
    [
      { host_id: "sandbox", name: "Build box", sandbox_provider: "modal", status: "online" },
      { host_id: "laptop", name: "Developer laptop", sandbox_provider: null, status: "online" },
      { host_id: "test-box", name: "Work box", sandbox_provider: "test-sandbox", status: "online" },
    ],
  );
  const summary: NonNullable<ProjectIdentity["active_session"]> = {
    id: "session",
    title: null,
    state: "idle",
    updated_at: 1,
    pending_elicitations_count: 0,
    blocked_on: null,
    harness: "codex",
    host_id: null,
  };
  const cases: {
    name: string;
    fields: Partial<typeof summary>;
    listedHostId?: string | null;
    harness?: string;
    environment: string;
  }[] = [
    {
      name: "Lead",
      fields: { host_id: "laptop", harness: "claude-native", model: "  claude-opus-4-8  " },
      harness: "Claude Code · claude-opus-4-8",
      environment: "Developer laptop",
    },
    { name: "Builder", fields: { host_id: "sandbox" }, environment: "Modal Sandbox" },
    {
      name: "Bound sandbox role",
      fields: { host_id: "bound-sandbox", is_sandbox: true, sandbox_status: null },
      listedHostId: "bound-sandbox",
      environment: "Sandbox",
    },
    {
      name: "Older roster bound role",
      fields: { host_id: undefined },
      listedHostId: "sandbox",
      environment: "Modal Sandbox",
    },
    { name: "Reviewer", fields: { host_id: "test-box" }, environment: "Test-sandbox Sandbox" },
    { name: "Local role", fields: { host_id: null }, environment: "Local machine" },
    {
      name: "Unknown role",
      fields: { harness: "auto" },
      harness: "Unknown",
      environment: "Local machine",
    },
    {
      name: "Older server role",
      fields: { harness: undefined, host_id: undefined },
      harness: "Unknown",
      environment: "Unknown",
    },
    {
      name: "Starting role",
      fields: { is_sandbox: true, sandbox_status: "starting" },
      environment: "Sandbox (starting)",
    },
    {
      name: "Failed sandbox role",
      fields: { is_sandbox: true, sandbox_status: "failed" },
      environment: "Sandbox (failed)",
    },
    {
      name: "Default role",
      fields: { harness: "auto", harness_uses_agent_default: true },
      harness: "Agent default",
      environment: "Local machine",
    },
    {
      name: "Default model role",
      fields: { model: null, model_uses_agent_default: true },
      harness: "Codex · Agent default",
      environment: "Local machine",
    },
    { name: "Remote role", fields: { host_id: "unlisted-host" }, environment: "Remote host" },
    {
      name: "Shared sandbox role",
      fields: { host_id: "unlisted-sandbox", is_sandbox: true },
      environment: "Sandbox",
    },
  ];
  const roles = cases.map(({ name, fields }, index) => ({
    ...REVIEWER,
    id: `role-${index}`,
    name,
    is_lead: index === 0,
    active_session_id: `session-${index}`,
    session_overrides: { harness: "hidden-saved-harness", host_id: "hidden-saved-host" },
    active_session: { ...summary, ...fields, id: `session-${index}` },
  }));
  setMembers([
    ...roles,
    WRITER,
    {
      ...REVIEWER,
      id: "retired",
      name: "Former role",
      retired: { retired_at: 1, reason: "Finished" },
    },
  ]);
  client.setQueryData(LIST_KEY, {
    pages: [
      sessionRowsPage(
        roles.map((role, index) =>
          wireListRow(role.active_session_id!, {
            status: "idle",
            ...(cases[index].listedHostId !== undefined
              ? { host_id: cases[index].listedHostId }
              : {}),
          }),
        ),
      ),
    ],
    pageParams: [undefined],
  });
  watch(LIST_KEY);
  renderTeam(true);
  for (const { name, harness = "Codex", environment } of cases) {
    const row = screen.getByRole("link", { name });
    expect(row).toHaveAccessibleDescription(
      `Harness: ${harness}. Environment: ${environment}. Idle`,
    );
    expect(within(row).getByRole("img", { name: `Harness: ${harness}` })).not.toHaveAttribute(
      "tabindex",
    );
    expect(
      within(row).getByRole("img", { name: `Environment: ${environment}` }),
    ).not.toHaveAttribute("tabindex");
    expect(row.querySelector("a, button, input, select, textarea, [tabindex]")).toBeNull();
  }
  expect(
    within(screen.getByRole("button", { name: "Writer" })).queryByTestId("session-row-meta"),
  ).toBeNull();
  expect(screen.queryByRole("link", { name: "Former role" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Overview" })).toBeNull();
  expect(screen.queryByText(/hidden-saved/)).toBeNull();
  await waitFor(() => expect(TeamSocket.instances.length).toBeGreaterThan(0));
  act(() => {
    const socket = TeamSocket.instances.at(-1)!;
    socket.open();
    socket.emit({
      type: "changed",
      items: [
        {
          ...WIRE_STREAMED_ROW,
          id: roles.find((role) => role.name === "Local role")!.active_session_id,
          status: "running",
          harness: "codex",
          host_id: null,
        },
      ],
    });
  });
  const localRow = screen.getByRole("link", { name: "Local role" });
  await waitFor(() =>
    expect(localRow).toHaveAccessibleDescription(
      "Harness: Codex. Environment: Local machine. Running",
    ),
  );
  expect(
    within(localRow).getByRole("img", { name: "Environment: Local machine" }),
  ).toBeInTheDocument();
  const lead = screen.getByRole("link", { name: "Lead" });
  const harnessIcon = within(lead).getByRole("img", {
    name: "Harness: Claude Code · claude-opus-4-8",
  });
  const metadataLine = harnessIcon.parentElement!;
  expect(within(metadataLine).getByText("Claude Code")).toBeVisible();
  expect(metadataLine).toHaveClass("text-xs", "text-muted-foreground");
  expect(within(lead).getByText("Lead").parentElement).toBe(metadataLine.parentElement);
  expect(metadataLine.parentElement).toHaveClass("flex", "flex-col");
  expect(
    within(metadataLine).getByRole("img", { name: "Environment: Developer laptop" }),
  ).toBeVisible();
  await user.hover(harnessIcon);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Claude Code · claude-opus-4-8");
  await user.keyboard("{Escape}");
  await user.unhover(harnessIcon);
  const environmentIcon = within(lead).getByRole("img", {
    name: "Environment: Developer laptop",
  });
  await user.hover(environmentIcon);
  await waitFor(() => expect(screen.getByRole("tooltip")).toHaveTextContent("Developer laptop"));
  await user.keyboard("{Escape}");
  await user.unhover(environmentIcon);
  const defaultModel = within(screen.getByRole("link", { name: "Default model role" })).getByRole(
    "img",
    { name: "Harness: Codex · Agent default" },
  );
  await user.hover(defaultModel);
  await waitFor(() =>
    expect(screen.getByRole("tooltip")).toHaveTextContent("Codex · Agent default"),
  );
  await user.keyboard("{Escape}");
  await user.unhover(defaultModel);
  act(() => lead.focus());
  await user.tab();
  expect(screen.getByRole("button", { name: "Pin Lead" })).toHaveFocus();
  expect(screen.queryByRole("complementary", { name: "Role session" })).toBeNull();
  expect(sessionReads).toEqual([]);
});

it.each([false, true])(
  "observes hosts cache updates without a Team read, initially cached: %s",
  async (cached) => {
    const hostsKey = ["hosts", { includeSandbox: true }];
    const hosts = [
      {
        host_id: "remote-host",
        name: "Developer laptop",
        sandbox_provider: null,
        status: "online",
      },
      { host_id: "sandbox-host", name: "Build box", sandbox_provider: "modal", status: "online" },
    ];
    if (cached) client.setQueryData(hostsKey, hosts);
    setMembers(
      [false, true].map((sandbox) => ({
        ...REVIEWER,
        id: sandbox ? "sandbox" : "remote",
        name: sandbox ? "Sandbox role" : "Remote role",
        active_session: {
          id: "reviewer-1",
          title: null,
          state: "idle",
          updated_at: 1,
          pending_elicitations_count: 0,
          blocked_on: null,
          host_id: sandbox ? "sandbox-host" : "remote-host",
          is_sandbox: sandbox,
        },
      })),
    );
    setSession({ status: "idle" });
    renderTeam(true);
    const remote = screen.getByRole("link", { name: "Remote role" });
    const sandbox = screen.getByRole("link", { name: "Sandbox role" });
    expect(remote).toHaveAccessibleDescription(
      `Harness: Unknown. Environment: ${cached ? "Developer laptop" : "Remote host"}. Idle`,
    );
    expect(sandbox).toHaveAccessibleDescription(
      `Harness: Unknown. Environment: ${cached ? "Modal Sandbox" : "Sandbox"}. Idle`,
    );
    expect(remote).not.toHaveTextContent("remote-host");
    expect(sandbox).not.toHaveTextContent("sandbox-host");
    expect(hostReads).toEqual([]);
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["hosts"] });
    });
    expect(hostReads).toEqual([]);
    act(() => {
      client.setQueryData(
        hostsKey,
        hosts.map((host) =>
          host.host_id === "remote-host" ? { ...host, name: "Renamed laptop" } : host,
        ),
      );
    });
    await waitFor(() => {
      expect(remote).toHaveAccessibleDescription(
        "Harness: Unknown. Environment: Renamed laptop. Idle",
      );
      expect(sandbox).toHaveAccessibleDescription(
        "Harness: Unknown. Environment: Modal Sandbox. Idle",
      );
    });
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["hosts"] });
    });
    expect(hostReads).toEqual([]);
  },
);

it("names the live harness in its icon and tooltip without another read", async () => {
  initChatStore(client);
  let streamController!: ReadableStreamDefaultController<Uint8Array>;
  onTestFinished(() => {
    conversationRegistry.clear();
    streamController?.close();
  });
  sessionStream = () =>
    new Response(
      new ReadableStream<Uint8Array>({
        start(controller) {
          streamController = controller;
        },
      }),
      { headers: { "Content-Type": "text/event-stream" } },
    );
  const patches: unknown[] = [];
  let canonicalModel: string | null = "canonical-model";
  detail = (id, init) => {
    if (init?.method === "PATCH") patches.push(JSON.parse(String(init.body)));
    return Response.json({
      id,
      status: "idle",
      harness: "claude-native",
      model_override: init?.method === "PATCH" ? canonicalModel : null,
      llm_model: null,
      items: [],
    });
  };
  setMembers([
    {
      ...REVIEWER,
      active_session: {
        id: "reviewer-1",
        title: null,
        state: "idle",
        updated_at: 1,
        pending_elicitations_count: 0,
        blocked_on: null,
        harness: "codex",
        model: null,
        model_uses_agent_default: true,
      },
    },
  ]);
  setSession({ status: "running", agent_name: "claude-native-ui", harness: "claude-native" });
  renderTeam(true);
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Claude Code · Agent default. Environment: Unknown. Running",
  );
  expect(reviewer()).not.toHaveTextContent("claude-native-ui");
  expect(reviewer().querySelector('[data-harness-icon="claude"]')).not.toBeNull();
  const icon = within(reviewer()).getByRole("img", {
    name: "Harness: Claude Code · Agent default",
  });
  await userEvent.hover(icon);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Claude Code");
  await userEvent.unhover(icon);
  act(() =>
    setSession({ status: "running", agent_name: "custom_agent", harness: "future-harness" }),
  );
  expect(reviewer()).toHaveAccessibleDescription(
    "Harness: Future Harness · Agent default. Environment: Unknown. Running",
  );
  expect(reviewer()).not.toHaveTextContent("future-harness");
  const liveIcon = within(reviewer()).getByRole("img", {
    name: "Harness: Future Harness · Agent default",
  });
  await userEvent.hover(liveIcon);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Future Harness");
  expect(sessionReads).toEqual([]);
  await userEvent.unhover(liveIcon);
  await act(async () => useChatStore.getState().switchTo("reviewer-1"));
  const mountedRow = reviewer();
  const rosterRequests = rosterReads.length;
  const hostRequests = [...hostReads];
  const [listed] = members;
  // What the server's roster reports: a harness report outranks the requested model.
  const serverModel = (model: string | null) => {
    members = [
      {
        ...listed,
        active_session: { ...listed.active_session!, model, model_uses_agent_default: !model },
      },
    ];
  };
  const description = (model: string) =>
    `Harness: Future Harness · ${model}. Environment: Unknown. Running`;
  serverModel("canonical-model");
  await act(async () => {
    await useChatStore.getState().setModel("requested-model");
  });
  await waitFor(() =>
    expect(mountedRow).toHaveAccessibleDescription(description("canonical-model")),
  );
  // A report the page didn't see live, e.g. from before a reload, still wins over a new pick.
  serverModel("reported-before-reload");
  await act(async () => {
    await useChatStore.getState().setModel("another-model");
  });
  await waitFor(() =>
    expect(mountedRow).toHaveAccessibleDescription(description("reported-before-reload")),
  );
  // Turning Smart Routing on clears the picked model in the same PATCH.
  canonicalModel = null;
  serverModel(null);
  await act(async () => {
    await useChatStore.getState().setCostControlMode("on");
  });
  await waitFor(() => expect(mountedRow).toHaveAccessibleDescription(description("Agent default")));
  const afterPatches = rosterReads.length;
  // A live report updates the row in place, with no roster read.
  await act(async () => {
    streamController.enqueue(
      new TextEncoder().encode(
        `event: session.model\ndata: ${JSON.stringify({ conversation_id: "reviewer-1", model: "reported-model" })}\n\n`,
      ),
    );
  });
  await waitFor(() =>
    expect(mountedRow).toHaveAccessibleDescription(description("reported-model")),
  );
  expect(reviewer()).toBe(mountedRow);
  expect(patches).toEqual([
    { model_override: "requested-model" },
    { model_override: "another-model" },
    { cost_control_mode_override: "on", model_override: "default" },
  ]);
  // One roster read per model-changing PATCH, none for the report, and no host reads.
  expect(afterPatches - rosterRequests).toBe(3);
  expect(rosterReads).toHaveLength(afterPatches);
  expect(hostReads).toEqual(hostRequests);

  // A roster response captured before a live report cannot restore the old model.
  serverModel("reported-model");
  members = members.map((member) => ({ ...member, instructions: "Fresh roster instructions" }));
  const staleRoster = Response.json({ data: members, next_cursor: null });
  let resolveRoster!: (response: Response) => void;
  rosterResponse = new Promise((resolve) => {
    resolveRoster = resolve;
  });
  let refresh!: Promise<void>;
  act(() => {
    refresh = client.invalidateQueries({ queryKey: factoryKeys.identities(PROJECT_ID) });
  });
  await waitFor(() => expect(rosterReads).toHaveLength(afterPatches + 1));
  await act(async () => {
    streamController.enqueue(
      new TextEncoder().encode(
        `event: session.model\ndata: ${JSON.stringify({ conversation_id: "reviewer-1", model: "intermediate-reported-model" })}\n\n`,
      ),
    );
  });
  await waitFor(() =>
    expect(mountedRow).toHaveAccessibleDescription(description("intermediate-reported-model")),
  );
  await act(async () => {
    streamController.enqueue(
      new TextEncoder().encode(
        `event: session.model\ndata: ${JSON.stringify({ conversation_id: "reviewer-1", model: "newer-reported-model" })}\n\n`,
      ),
    );
  });
  await waitFor(() =>
    expect(mountedRow).toHaveAccessibleDescription(description("newer-reported-model")),
  );
  await act(async () => {
    resolveRoster(staleRoster);
    await refresh;
    expect(client.getQueryData<IdentityPage>(factoryKeys.identities(PROJECT_ID))?.data).toEqual([
      expect.objectContaining({
        instructions: "Fresh roster instructions",
        active_session: expect.objectContaining({ model: "newer-reported-model" }),
      }),
    ]);
  });
  await userEvent.hover(within(mountedRow).getByRole("img", { name: /^Harness: Future Harness/ }));
  expect(await screen.findByRole("tooltip")).toHaveTextContent("newer-reported-model");
  expect(reviewer()).toBe(mountedRow);
  expect(mountedRow).toHaveAccessibleDescription(description("newer-reported-model"));
  expect(rosterReads).toHaveLength(afterPatches + 1);
  expect(hostReads).toEqual(hostRequests);
});
