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
import { TooltipProvider } from "@/components/ui/tooltip";
import { getCurrentUserId, resolveIdentity } from "@/lib/identity";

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
let detail: (id: string) => Response;

beforeEach(async () => {
  vi.stubGlobal("WebSocket", TeamSocket);
  sessionReads = [];
  unwatch = [];
  detail = () => new Response("{}", { status: 503 });
  vi.stubGlobal("fetch", async (input: string | Request) => {
    const url = new URL(typeof input === "string" ? input : input.url, "http://localhost");
    if (url.pathname === "/v1/me") return Response.json({ user_id: "viewer@example.test" });
    if (url.pathname === "/v1/info") {
      return new Response(JSON.stringify({ features: { reduced_ui_polling: true } }));
    }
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
  setMembers([REVIEWER]);
});

afterEach(() => {
  cleanup();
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
  const [editor, setEditor] = useState<string>();
  const [session, setOpenSession] = useState<ProjectIdentity | null>(null);
  return (
    <div onClick={onClick}>
      <FactoryTeamPanel
        projectId={PROJECT_ID}
        reviewerSetupNeeded={false}
        focusOnOpen={false}
        onClose={() => {}}
        onEditTeam={setEditor}
        onOpenSession={setOpenSession}
      />
      {editor && <h1>Editing {editor}</h1>}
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

const reviewer = () => screen.getByRole("button", { name: "Reviewer" });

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
  expect(reviewer()).toHaveClass("pointer-coarse:pr-9");
  expect(reviewer()).not.toHaveClass("pointer-coarse:pr-16");
  expect(screen.getByText("No session").closest("button")).not.toHaveClass("pointer-coarse:pr-9");
  expect(screen.queryByRole("button", { name: /pin Reviewer/i })).toBeNull();
  expect(reads.mock.calls.filter(([key]) => key.startsWith("omnigent:factory-role-pins:"))).toEqual(
    [],
  );
  reads.mockRestore();
});

it("reserves touch space for chat and pin overlays without reserving desktop width", async () => {
  setMembers([LEAD, REVIEWER, WRITER]);
  setSession({ status: "idle" });
  renderTeam(true);
  const pin = screen.getByRole("button", { name: "Pin Reviewer" });
  await waitFor(() => expect(pin).toBeEnabled());
  const leadPin = screen.getByRole("button", { name: "Pin Lead" });
  const pinnedHeading = screen.getByRole("heading", { name: "Pinned" }).closest("li")!;
  expect(pinnedHeading.nextElementSibling).toContainElement(leadPin);
  expect(
    screen.getByRole("heading", { name: "Other roles" }).closest("li")!.nextElementSibling,
  ).toContainElement(pin);
  const chat = screen.getByRole("link", { name: "Open Reviewer chat" });
  for (const action of [chat, pin]) {
    expect(action).toHaveClass(
      "absolute",
      "top-1/2",
      "-translate-y-1/2",
      "opacity-0",
      "pointer-events-none",
      "group-hover/team-member:opacity-100",
      "group-hover/team-member:pointer-events-auto",
      "group-has-[:focus-visible]/team-member:opacity-100",
      "group-has-[:focus-visible]/team-member:pointer-events-auto",
      "focus-visible:opacity-100",
      "pointer-coarse:opacity-100",
      "pointer-coarse:pointer-events-auto",
    );
    expect(action.closest("li")).toBe(reviewer().closest("li"));
  }
  expect(chat).toHaveClass("right-8");
  expect(chat).toHaveAttribute("href", "/c/reviewer-1");
  expect(pin).toHaveClass("right-1");
  expect(pin.closest("li")).toHaveClass("relative");
  expect(pin.closest("li")).not.toHaveClass("flex");
  const leadRow = within(leadPin.closest("li")!).getByRole("button", { name: "Lead" });
  expect(reviewer()).toHaveClass("w-full", "px-2", "pointer-coarse:pr-16");
  expect(reviewer()).not.toHaveClass("pointer-coarse:pr-9");
  expect(leadRow).toHaveClass("w-full", "px-2", "pointer-coarse:pr-9");
  for (const row of [reviewer(), leadRow]) {
    expect(row).not.toHaveClass("pr-9");
    expect(row).not.toHaveClass("pr-16");
  }
  expect(leadRow).toHaveAttribute("title", "Open role");
  expect(leadRow).toHaveAccessibleDescription("No session");
  expect(screen.queryByRole("link", { name: "Open Lead chat" })).toBeNull();
  await userEvent.click(leadRow);
  expect(screen.getByRole("heading", { name: "Editing orchestrator" })).toBeVisible();
  expect(screen.queryByRole("complementary", { name: "Role session" })).toBeNull();
  expect(pin.querySelector("svg")).not.toHaveClass("fill-current");
  expect(leadPin).toHaveClass("absolute", "opacity-0");
  expect(pin).toHaveAttribute("aria-pressed", "false");
  await userEvent.hover(pin);
  expect(await screen.findByRole("tooltip")).toHaveTextContent("Pin to sidebar");

  cleanup();
  renderTeam(false);
  const chatWithoutPin = screen.getByRole("link", { name: "Open Reviewer chat" });
  expect(reviewer()).toHaveClass("w-full", "px-2", "pointer-coarse:pr-9");
  expect(reviewer()).not.toHaveClass("pointer-coarse:pr-16", "pr-9", "pr-16");
  expect(chatWithoutPin).toHaveClass("right-1", "pointer-coarse:opacity-100");
  expect(chatWithoutPin).not.toHaveClass("right-8");
  expect(chatWithoutPin.closest("li")).toBe(reviewer().closest("li"));
  expect(screen.queryByRole("button", { name: "Pin Reviewer" })).toBeNull();
  expect(screen.getByRole("button", { name: "Lead" })).not.toHaveClass(
    "pointer-coarse:pr-9",
    "pointer-coarse:pr-16",
  );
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
  const chat = screen.getByRole("link", { name: "Open Reviewer chat" });
  expect(pin).toHaveAttribute("aria-pressed", "false");
  for (const action of [chat, pin, leadPin]) {
    expect(action).not.toHaveClass(
      "bg-background",
      "hover:bg-muted",
      "aria-expanded:bg-muted",
      "dark:hover:bg-muted/50",
    );
    expect(action).toHaveClass(
      "bg-transparent",
      "hover:bg-transparent",
      "aria-expanded:bg-transparent",
      "dark:hover:bg-transparent",
    );
    expect(action).toHaveClass("pointer-coarse:opacity-100");
  }
  expect(leadPin).toHaveClass("text-foreground");
  expect(reviewer()).toHaveClass("pointer-coarse:pr-16");
  expect(screen.getByRole("button", { name: "Lead" })).toHaveClass("pointer-coarse:pr-9");
  expect(screen.getByRole("button", { name: "Lead" })).toHaveAccessibleDescription("No session");
  for (const status of [
    screen.getByText("Idle"),
    ...screen.getAllByText("No session"),
    reviewer().lastElementChild,
  ]) {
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
  expect(chat).toHaveFocus();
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
  expect(pin).toHaveClass("text-foreground");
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
  expect(reviewer()).toHaveAccessibleDescription("Idle");
  expect(screen.queryByRole("complementary", { name: "Role session" })).toBeNull();
  act(() => reviewer().focus());
  await userEvent.keyboard("{Enter}");
  expect(screen.getByRole("heading", { name: "Editing reviewer" })).toBeVisible();
  expect(screen.queryByRole("complementary", { name: "Role session" })).toBeNull();
});

it("follows a listed role session through its states without any request", () => {
  setSession({ status: "running" });
  renderTeam(true);
  expect(reviewer()).toHaveAccessibleDescription("Running");
  expect(screen.getByText("Running")).not.toHaveAttribute("data-slot", "badge");
  expect(screen.getByText("Running")).toHaveClass("text-xs", "text-muted-foreground");
  expect(reviewer()).toHaveAttribute("title", "Open role");

  act(() => setSession({ status: "running", pending_elicitations_count: 1 }));
  expect(reviewer()).toHaveAccessibleDescription("Needs response");
  expect(screen.getByText("Needs response")).toHaveAttribute("data-slot", "badge");
  expect(screen.getByText("Needs response")).toHaveClass(
    "pointer-fine:group-hover/team-member:opacity-0",
    "pointer-fine:group-has-[:focus-visible]/team-member:opacity-0",
  );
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
  expect(screen.getByText("Failed")).toHaveClass(
    "pointer-fine:group-hover/team-member:opacity-0",
    "pointer-fine:group-has-[:focus-visible]/team-member:opacity-0",
  );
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
  expect(screen.getByRole("button", { name: "Lead" })).toHaveAccessibleDescription("Running");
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

it("rebinds the status and session link when a role gets a replacement session", async () => {
  setSession({ status: "running", pending_elicitations_count: 1 });
  detail = (id) => new Response(JSON.stringify({ id, created_at: 1, status: "idle" }));
  renderTeam();
  expect(reviewer()).toHaveAccessibleDescription("Needs response");
  act(() => setMembers([{ ...REVIEWER, active_session_id: "reviewer-2" }]));
  await waitFor(() =>
    expect(screen.getByRole("link", { name: "Open Reviewer chat" })).toHaveAttribute(
      "href",
      "/c/reviewer-2",
    ),
  );
  await waitFor(() => expect(reviewer()).toHaveAccessibleDescription("Idle"));
  expect(sessionReads).toEqual(["reviewer-2"]);
  reviewer().focus();
  await userEvent.keyboard("{Enter}");
  expect(screen.getByRole("heading", { name: "Editing reviewer" })).toBeVisible();
  expect(screen.queryByRole("complementary", { name: "Role session" })).toBeNull();
  screen.getByRole("link", { name: "Open Reviewer chat" }).focus();
  await userEvent.keyboard("{Enter}");
  expect(screen.getByRole("complementary", { name: "Role session" })).toHaveTextContent(
    "reviewer-2",
  );
  expect(screen.getByRole("list", { name: "Team members" })).toBeVisible();
  expect(screen.queryByRole("heading", { name: "Full session chat" })).toBeNull();
});
