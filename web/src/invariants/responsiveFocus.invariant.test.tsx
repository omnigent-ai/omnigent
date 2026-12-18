// Standing invariants for state that must survive a viewport crossing the mobile
// breakpoint, for focus requests, and for the accessible names of core actions.
// The page runs its real breakpoint hook against a viewport the test resizes.

import { QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { MOBILE_BREAKPOINT_PX, useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useSession } from "@/hooks/useSession";
import { useSessionJournal } from "@/hooks/useSessionJournal";
import type * as SessionJournalHooks from "@/hooks/useSessionJournal";
import { useWorkflow, useWorkflowRuns, type WorkflowDetail } from "@/hooks/useWorkflow";
import type * as WorkflowHooks from "@/hooks/useWorkflow";
import type * as RoutingModule from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { WorkflowDetailPage } from "@/pages/WorkflowDetailPage";
import { useChatStore } from "@/store/chatStore";

import {
  createInvariantQueryClient,
  installControllableViewport,
  type ControllableViewport,
} from "./harness";

vi.mock("@/hooks/useWorkflow", async (importOriginal) => ({
  ...(await importOriginal<typeof WorkflowHooks>()),
  useWorkflow: vi.fn(),
  useWorkflowRuns: vi.fn(),
}));
vi.mock("@/hooks/useSessionJournal", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionJournalHooks>()),
  useSessionJournal: vi.fn(),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: vi.fn(),
}));
// The chat has its own tests; this stand-in exposes the controls the page wires up.
vi.mock("@/components/workflows/WorkflowPlanningChat", () => ({
  WorkflowPlanningChat: ({
    workflow,
    onClose,
    expanded,
    onExpandedChange,
  }: {
    workflow: WorkflowDetail;
    onClose: () => void;
    expanded?: boolean;
    onExpandedChange?: (expanded: boolean) => void;
  }) => (
    <div data-testid="planning-chat" data-session={workflow.planning_session_id}>
      {onExpandedChange && (
        <button type="button" onClick={() => onExpandedChange(!expanded)}>
          {expanded ? "Collapse planning chat" : "Expand planning chat"}
        </button>
      )}
      <button type="button" onClick={onClose}>
        Close planning chat
      </button>
    </div>
  ),
}));
vi.mock("@/hooks/useSavedWorkflows", () => ({
  useDeleteWorkflow: () => ({ mutate: () => {}, isPending: false }),
  useSavedWorkflows: () => ({ workflows: [], isLoading: false, isError: false }),
}));
vi.mock("@/hooks/useNow", () => ({ useNow: () => new Date("2026-01-01T00:00:00Z") }));
vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => "loading" }));
vi.mock("@/components/workflows/WorkflowStepsGraph", () => ({
  WorkflowStepsGraph: () => <div data-testid="workflow-steps-graph" />,
  WorkflowGraphOverlay: () => null,
}));
vi.mock("@/components/workflows/WorkflowSessionDialog", () => ({
  WorkflowSessionDialog: () => null,
}));
vi.mock("@/components/scheduled/CreateScheduledTaskDialog", () => ({
  CreateScheduledTaskDialog: () => null,
}));
vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));
vi.mock("@/components/workflows/WorkflowAutomations", () => ({
  WorkflowAutomations: () => null,
}));
vi.mock("@/lib/routing", async (importOriginal) => ({
  ...(await importOriginal<typeof RoutingModule>()),
  useNavigate: () => () => {},
  useParams: () => ({ workflowId: "workflow_1" }),
}));

const DESKTOP_WIDTH_PX = MOBILE_BREAKPOINT_PX + 200;
const MOBILE_WIDTH_PX = MOBILE_BREAKPOINT_PX - 400;
const PLANNING_SESSION_ID = "c".repeat(32);

const WORKFLOW: WorkflowDetail = {
  id: "workflow_1",
  name: "Triage flaky tests",
  description: "Finds a flaky test and fixes it.",
  steps: [
    { id: "explore", name: "Explore the failures", goal: null, depends_on: [] },
    { id: "fix", name: "Fix the test", goal: "The suite passes", depends_on: ["explore"] },
  ],
};
const DRAFT: WorkflowDetail = { ...WORKFLOW, steps: [], is_draft: true };

function mockWorkflow(workflow: WorkflowDetail): void {
  vi.mocked(useWorkflow).mockReturnValue({
    data: workflow,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  } as unknown as ReturnType<typeof useWorkflow>);
}

function renderPage() {
  const client = createInvariantQueryClient();
  return render(<WorkflowDetailPage />, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>
        <MemoryRouter>{children}</MemoryRouter>
      </QueryClientProvider>
    ),
  });
}

describe("WorkflowDetailPage across the mobile breakpoint", () => {
  let viewport: ControllableViewport;

  const resizeTo = (widthPx: number) => act(() => viewport.setWidth(widthPx));
  const button = (name: string) => screen.getByRole("button", { name });
  const queryButton = (name: string) => screen.queryByRole("button", { name });

  beforeEach(() => {
    viewport = installControllableViewport(DESKTOP_WIDTH_PX);
    vi.mocked(useWorkflowRuns).mockReturnValue({
      data: { pages: [{ runs: [], nextCursor: null }], pageParams: [null] },
      isLoading: false,
      isError: false,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
    } as unknown as ReturnType<typeof useWorkflowRuns>);
    vi.mocked(useSessionJournal).mockReturnValue({
      entries: [],
      isLoading: false,
      error: null,
      hasOlder: false,
      loadingOlder: false,
      loadOlder: vi.fn(),
      retry: vi.fn(),
    });
    vi.mocked(useSession).mockImplementation((id) => ({
      session: id ? ({ id, archived: false, labels: {} } as Session) : null,
      isLoading: false,
      error: null,
    }));
  });

  afterEach(() => {
    cleanup();
    useChatStore.getState().clearSideChatComposer(PLANNING_SESSION_ID);
    viewport.restore();
  });

  it("drives the page's real breakpoint hook, and leaves no listener behind", () => {
    // Guards the suite itself: a mocked hook would make every case below vacuous.
    expect(vi.isMockFunction(useIsMobileViewport)).toBe(false);
    mockWorkflow(DRAFT);
    const view = renderPage();
    expect(screen.getByRole("complementary", { name: "Workflow planning chat" })).toBeVisible();

    resizeTo(MOBILE_BREAKPOINT_PX - 1);
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(screen.getByRole("dialog", { name: "Create plan" })).toBeInTheDocument();

    resizeTo(MOBILE_BREAKPOINT_PX);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("complementary", { name: "Workflow planning chat" })).toBeVisible();

    view.unmount();
    expect(viewport.listenerCount()).toBe(0);
  });

  it.each([
    ["its close button", () => fireEvent.click(button("Close planning chat"))],
    ["Escape", () => fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" })],
  ])(
    "shows the page again after an expanded planner is closed on a phone by %s",
    (_label, closeSheet) => {
      mockWorkflow(DRAFT);
      renderPage();
      const page = screen.getByTestId("workflow-detail-page");

      fireEvent.click(button("Expand planning chat"));
      expect(page).toHaveClass("invisible");

      // Narrowed, the planner is a sheet over a visible page, with nothing to expand.
      resizeTo(MOBILE_WIDTH_PX);
      expect(page).not.toHaveClass("invisible");
      expect(queryButton("Expand planning chat")).toBeNull();

      closeSheet();
      expect(screen.queryByTestId("planning-chat")).toBeNull();

      resizeTo(DESKTOP_WIDTH_PX);
      expect(page).not.toHaveClass("invisible");
      fireEvent.click(button("Create plan"));

      // Reopened beside the page, not over it.
      expect(screen.getByTestId("planning-chat")).toBeInTheDocument();
      expect(page).not.toHaveClass("invisible");
      expect(screen.getByTestId("workflow-planner-panel")).not.toHaveClass("absolute");
      expect(button("Expand planning chat")).toBeInTheDocument();
    },
  );

  describe("composer focus from Edit plan with agent", () => {
    const composerRequest = () => useChatStore.getState().sideChatComposers[PLANNING_SESSION_ID];

    beforeEach(() => {
      mockWorkflow({ ...WORKFLOW, planning_session_id: PLANNING_SESSION_ID });
    });

    it.each([
      ["a wide screen", DESKTOP_WIDTH_PX],
      ["a phone", MOBILE_WIDTH_PX],
    ])("queues focus while the planning session is still loading, on %s", (_label, widthPx) => {
      vi.mocked(useSession).mockReturnValue({ session: null, isLoading: true, error: null });
      resizeTo(widthPx);
      renderPage();

      fireEvent.click(button("Edit plan with agent"));

      expect(screen.getByTestId("planning-chat")).toHaveAttribute(
        "data-session",
        PLANNING_SESSION_ID,
      );
      // The request waits in the store for the composer that mounts once the session loads.
      expect(composerRequest()?.autoFocus).toBe(true);
    });

    it.each([
      ["archived", { session: { archived: true, labels: {} } as Session, error: null }],
      ["deleted", { session: null, error: new ApiError("Session not found", 404, null) }],
    ])("queues no focus for a planning session that was %s", (_label, state) => {
      vi.mocked(useSession).mockReturnValue({ ...state, isLoading: false });
      renderPage();

      fireEvent.click(button("Edit plan with agent"));

      // The planner still opens, to offer a new chat, but nothing is left queued.
      expect(screen.getByTestId("planning-chat")).toBeInTheDocument();
      expect(composerRequest()).toBeUndefined();
    });
  });

  describe("accessible names of core actions", () => {
    it.each([
      ["a wide screen", DESKTOP_WIDTH_PX],
      ["a phone", MOBILE_WIDTH_PX],
    ])("names every owner action on %s", (_label, widthPx) => {
      resizeTo(widthPx);
      mockWorkflow(WORKFLOW);
      renderPage();

      for (const name of ["Edit plan with agent", "Delete workflow", "Clone", "Run"]) {
        expect(button(name)).toBeEnabled();
      }
      // Every button on the page, icon-only ones included, has a name to announce.
      for (const control of screen.getAllByRole("button")) {
        expect(control).toHaveAccessibleName();
      }
    });

    it("keeps the names on actions a viewer cannot use", () => {
      mockWorkflow({ ...WORKFLOW, viewer_role: "viewer", owner_display_name: "Owner" });
      renderPage();

      for (const name of ["Edit plan with agent", "Delete workflow", "Share workflow"]) {
        expect(button(name)).toBeDisabled();
      }
      for (const name of ["Clone", "Run"]) expect(button(name)).toBeEnabled();
    });

    it("names the phone planner sheet for what it does", () => {
      resizeTo(MOBILE_WIDTH_PX);
      mockWorkflow(WORKFLOW);
      renderPage();

      fireEvent.click(button("Edit plan with agent"));

      expect(screen.getByRole("dialog", { name: "Edit plan" })).toBeInTheDocument();
    });
  });
});
