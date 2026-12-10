// Team journeys guard runtime attention, incomplete cache reads and role session replacement.
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  type QueryKey,
} from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import { factoryKeys, type ProjectIdentity } from "@/lib/factoryApi";
import { sessionRowsPage } from "@/lib/sidebarData";
import { wireListRow } from "@/test/sessionListWire";
import { FactoryTeamPanel } from "./FactoryTeamPanel";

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
let client: QueryClient;
let unwatch: (() => void)[];
const openSession = vi.fn();

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: Infinity, gcTime: Infinity } },
  });
  unwatch = [];
  openSession.mockReset();
  vi.stubGlobal("fetch", () => {
    throw new Error("The Team panel must reuse loaded data without new requests");
  });
  setMembers([REVIEWER]);
});

afterEach(() => {
  cleanup();
  for (const stop of unwatch) stop();
  client.clear();
  vi.unstubAllGlobals();
});

function setMembers(members: ProjectIdentity[]) {
  client.setQueryData(factoryKeys.identities(PROJECT_ID), { data: members });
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
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("updates runtime status through approval, cancellation and terminal-block transitions without exposing prompts", () => {
  setSession({ status: "running" });
  renderTeam();
  const reviewer = screen.getByRole("link", { name: "Reviewer" });
  expect(reviewer).toHaveAccessibleDescription("Running");
  expect(reviewer).toHaveAttribute("title", "Open session");

  act(() => setSession({ status: "running", pending_elicitations_count: 1 }));
  expect(reviewer).toHaveAccessibleDescription("Needs response");
  expect(screen.getByText("Needs response")).toHaveAttribute("data-slot", "badge");

  act(() => setSession({ status: "idle", pending_elicitations_count: 0 }));
  expect(reviewer).toHaveAccessibleDescription("Idle");
  act(() => setSession({ status: "running", blocked_on: "private permission prompt" }));
  expect(reviewer).toHaveAccessibleDescription("Needs response");
  expect(screen.queryByText(/private permission prompt/)).not.toBeInTheDocument();

  act(() => setSession({ status: "running", blocked_on: null }));
  expect(reviewer).toHaveAccessibleDescription("Running");
  act(() => setSession({ status: "idle", background_work_running: true }));
  expect(reviewer).toHaveAccessibleDescription("Running in background");
  act(() => setSession({ status: "failed" }));
  expect(reviewer).toHaveAccessibleDescription("Failed");
  act(() => setSession({ status: "idle", labels: { "omnigent.latest_activity_error": "error" } }));
  expect(reviewer).toHaveAccessibleDescription("Failed");
  act(() =>
    setSession({ status: "idle", labels: { "omnigent.latest_activity_error": "disconnected" } }),
  );
  expect(reviewer).toHaveAccessibleDescription("Disconnected");
  act(() => setSession({ status: "idle" }));
  expect(reviewer).toHaveAccessibleDescription("Idle");
  act(() => setSession({ status: "idle", pending_elicitations_count: 1 }));
  expect(reviewer).toHaveAccessibleDescription("Needs response");
});

it("shows Unknown for absent, incomplete and failed reads, then recovers from a successful update", async () => {
  renderTeam();
  const reviewer = screen.getByRole("link", { name: "Reviewer" });
  expect(reviewer).toHaveAccessibleDescription("Unknown");
  act(() => setSession({ status: undefined }));
  expect(reviewer).toHaveAccessibleDescription("Unknown");
  act(() => setSession({ status: "idle" }));
  expect(reviewer).toHaveAccessibleDescription("Idle");

  await act(async () => {
    await client
      .fetchQuery({
        queryKey: LIST_KEY,
        staleTime: 0,
        queryFn: () => Promise.reject(new Error("Session list unavailable")),
      })
      .catch(() => {});
  });
  expect(reviewer).toHaveAccessibleDescription("Unknown");
  act(() => setSession({ status: "running" }));
  expect(reviewer).toHaveAccessibleDescription("Running");

  act(() => setSession({ status: "running", blocked_on: "terminal permission" }));
  act(() => {
    const key = ["conversation-backfill", "reviewer-1"];
    client.setQueryData(
      key,
      wireListRow("reviewer-1", {
        status: "running",
        blocked_on: undefined,
        background_work_running: undefined,
      }),
      { updatedAt: client.getQueryState(LIST_KEY)!.dataUpdatedAt + 1_000 },
    );
    watch(key);
  });
  expect(reviewer).toHaveAccessibleDescription("Needs response");
  act(() => {
    setSession({ status: "idle", background_work_running: true });
    client.setQueryData(
      ["conversation-backfill", "reviewer-1"],
      wireListRow("reviewer-1", {
        status: "idle",
        blocked_on: null,
        background_work_running: undefined,
      }),
      { updatedAt: client.getQueryState(LIST_KEY)!.dataUpdatedAt + 1_000 },
    );
  });
  expect(reviewer).toHaveAccessibleDescription("Running in background");
  act(() => client.removeQueries({ queryKey: LIST_KEY }));
  expect(reviewer).toHaveAccessibleDescription("Unknown");
  act(() => setSession({ status: "running" }));
  expect(reviewer).toHaveAccessibleDescription("Running");

  act(() => {
    const key = ["conversation-backfill", "reviewer-1"];
    client.setQueryData(key, null);
    watch(key);
  });
  expect(reviewer).toHaveAccessibleDescription("Unknown");
  act(() => client.removeQueries({ queryKey: ["conversation-backfill"] }));
  expect(reviewer).toHaveAccessibleDescription("Running");
  act(() => client.removeQueries({ queryKey: LIST_KEY }));
  expect(reviewer).toHaveAccessibleDescription("Unknown");
});

it("rebinds the status and session link when a role gets a replacement session, with keyboard navigation", async () => {
  setSession({ status: "running", pending_elicitations_count: 1 });
  renderTeam();
  const reviewer = screen.getByRole("link", { name: "Reviewer" });
  expect(reviewer).toHaveAccessibleDescription("Needs response");
  act(() => setMembers([{ ...REVIEWER, active_session_id: "reviewer-2" }]));
  await waitFor(() => expect(reviewer).toHaveAttribute("href", "/c/reviewer-2"));
  expect(reviewer).toHaveAccessibleDescription("Unknown");
  act(() => setSession({ status: "idle" }, "reviewer-2"));
  expect(reviewer).toHaveAccessibleDescription("Idle");
  reviewer.focus();
  await userEvent.keyboard("{Enter}");
  expect(openSession).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({ id: "reviewer", active_session_id: "reviewer-2" }),
  );
  expect(screen.queryByRole("heading", { name: "Session chat" })).toBeNull();
});

it("reads existing global and pinned session caches for different team roles", () => {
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
  expect(screen.getByRole("link", { name: "Reviewer" })).toHaveAccessibleDescription(
    "Needs response",
  );
});

it("does not report healthy status from an inactive list snapshot", () => {
  client.setQueryData(LIST_KEY, {
    pages: [sessionRowsPage([wireListRow("reviewer-1", { status: "idle" })])],
    pageParams: [undefined],
  });
  renderTeam();
  const reviewer = screen.getByRole("link", { name: "Reviewer" });
  expect(reviewer).toHaveAccessibleDescription("Unknown");
  let stop: () => void;
  act(() => {
    stop = watch(LIST_KEY);
  });
  expect(reviewer).toHaveAccessibleDescription("Idle");
  act(() => stop());
  expect(reviewer).toHaveAccessibleDescription("Unknown");
});
