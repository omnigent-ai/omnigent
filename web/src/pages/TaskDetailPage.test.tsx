// Tests for the scheduled-task DETAIL page (`/tasks/:taskId`): header + prompt
// + configuration + run-history rendering from mocked hooks, the header actions
// (Run now fires the mutation + shows a toast, delete navigates back, edit and
// share open their dialogs),
// and the run-row rendering rules: the LEFT status-icon column (failed triangle
// > skipped calendar-off > running spinner > succeeded-unread brand-accent dot > succeeded-read grey dot),
// duration, errorCode messages, and the whole-row click affordance (a run with a
// conversation is a link; a skipped run is not) — never a fabricated summary.
//
// All data hooks are mocked at their seam; the edit dialog is stubbed so we
// only assert it opened. useParams/useNavigate come from `@/lib/routing`.

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { factoryKeys } from "@/lib/factoryApi";
import factorySlackManager from "@/components/scheduled/__fixtures__/factorySlackManager.json";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation, useNavigationType } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { TaskDetailPage } from "./TaskDetailPage";
import {
  emptyTriggerFields,
  encodeTriggerPrompt,
  renderTriggerPrompt,
} from "@/components/scheduled/triggerTemplates";
import { TooltipProvider } from "@/components/ui/tooltip";
import * as hooks from "@/hooks/useScheduledTasks";
import { useOptionalLoadedConversations } from "@/hooks/useSidebarData";
import type * as SidebarDataModule from "@/hooks/useSidebarData";
import {
  markConversationSeen,
  markConversationUnread,
  resetReadStateForTests,
  seedReadState,
} from "@/hooks/useUnseenConversations";
import type * as UnseenModule from "@/hooks/useUnseenConversations";
import { ScheduledTaskApiError } from "@/lib/scheduledTasksApi";
import type { ServerInfo } from "@/lib/capabilities";
import { useViewerId } from "@/hooks/useViewerId";
import type { SharedAutomation } from "@/components/PermissionsModal";
import type * as RoutingModule from "@/lib/routing";
import type * as SavedWorkflowsModule from "@/hooks/useSavedWorkflows";
import type {
  ScheduledTask,
  ScheduledTaskRun,
  ScheduledTaskRunPullRequest,
  ScheduledTaskRunSteps,
} from "@/lib/scheduledTasksApi";
import { conversation, conversationPage } from "@/test/sidebarMockHelpers";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import { usePlanStops } from "@/store/planStops";

const navigate = vi.fn();
let routeParams = { taskId: "st_1" };
vi.mock("@/lib/routing", async (importOriginal) => {
  const actual = await importOriginal<typeof RoutingModule>();
  return {
    ...actual,
    useNavigate: () => navigate,
    useParams: () => routeParams,
  };
});

vi.mock("@/hooks/useScheduledTasks", () => ({
  scheduledTaskRunsKey: (id: string) => ["scheduled-task-runs", id],
  useScheduledTask: vi.fn(),
  useScheduledTaskRuns: vi.fn(),
  useScheduledTaskRunSteps: vi.fn(() => new Map()),
  useScheduledTaskRunPullRequests: vi.fn(() => new Map()),
  useScheduledTaskRunStats: vi.fn(() => ({
    data: undefined,
    isError: false,
    isPlaceholderData: false,
  })),
  useUpdateScheduledTask: vi.fn(),
  useDeleteScheduledTask: vi.fn(),
  useRunScheduledTaskNow: vi.fn(),
}));
vi.mock("@/hooks/useSidebarData", async (importOriginal) => {
  const loadedPages = vi.fn();
  return {
    ...(await importOriginal<typeof SidebarDataModule>()),
    useOptionalLoadedConversations: loadedPages,
    ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(() => loadedPages()),
  };
});
// The graph has its own tests (React Flow runs out of memory in jsdom); here the
// full-screen view lists where each task stands.
vi.mock("@/components/workflows/WorkflowStepsGraph", () => ({
  WorkflowGraphOverlay: (props: {
    title: string;
    progress?: { step: { id: string }; state: string }[];
    onClose: () => void;
  }) => (
    <div data-testid="workflow-graph-overlay" data-title={props.title}>
      {props.progress?.map((item) => `${item.step.id}:${item.state}`).join(" ")}
      <button type="button" onClick={props.onClose}>
        Close graph
      </button>
    </div>
  ),
}));

const showToast = vi.fn();
vi.mock("@/components/ui/toast", () => ({ showToast: (...args: unknown[]) => showToast(...args) }));

// A session-based automation names the session copy its runs start from.
const defaultSessionSnapshot = (sessionId: string | null | undefined) =>
  sessionId ? { title: "Weekly rubric copy" } : null;
const sessionSnapshot = vi.fn(defaultSessionSnapshot);
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: (sessionId: string | null | undefined) => ({
    session: sessionSnapshot(sessionId),
    isLoading: false,
    error: null,
  }),
}));

// Agent / host catalogs — return simple lists so labels resolve.
const defaultAgentCatalog = (_options?: { pinnedAgentIds?: string[] }) => ({
  data: [{ id: "ag_1", name: "polly", display_name: "Polly", harness: null as string | null }],
});
const useAvailableAgents = vi.fn(defaultAgentCatalog);
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: (options?: { pinnedAgentIds?: string[] }) => useAvailableAgents(options),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: [{ host_id: "h_1", name: "My Laptop" }] }),
}));
vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({ data: [{ id: "proj_1", name: "Inbox" }] }),
}));

// The real read-state mirror, so unread verdicts come from actual state. Only
// seedRunUnreadBaseline is wrapped, to count auto-marks.
const { seedRunUnreadBaseline } = vi.hoisted(() => ({ seedRunUnreadBaseline: vi.fn() }));
vi.mock("@/hooks/useUnseenConversations", async (importOriginal) => {
  const actual = await importOriginal<typeof UnseenModule>();
  return {
    ...actual,
    seedRunUnreadBaseline: (conversationId: string, updatedAt: number) => {
      seedRunUnreadBaseline(conversationId, updatedAt);
      actual.seedRunUnreadBaseline(conversationId, updatedAt);
    },
  };
});

// Freeze the ticking clock so relative next-run text is deterministic.
vi.mock("@/hooks/useNow", () => ({
  useNow: () => new Date("2026-07-27T12:00:00Z"),
}));
// A run's workflow button names its workflow from the saved ones.
vi.mock("@/hooks/useSavedWorkflows", async (importOriginal) => ({
  ...(await importOriginal<typeof SavedWorkflowsModule>()),
  useSavedWorkflows: () => ({
    workflows: [{ id: "9".repeat(32), name: "Triage", description: "" }],
    isLoading: false,
    isError: false,
    refresh: () => undefined,
  }),
}));

// Stub the edit dialog to a marker that reports open + the task it edits.
vi.mock("@/components/scheduled/CreateScheduledTaskDialog", () => ({
  CreateScheduledTaskDialog: ({
    open,
    editingTask,
    sessionLink,
  }: {
    open: boolean;
    editingTask?: ScheduledTask | null;
    sessionLink?: string;
  }) =>
    open ? (
      <div
        data-testid="edit-dialog-open"
        data-editing-id={editingTask?.id ?? ""}
        data-session-link={sessionLink ?? ""}
      />
    ) : null,
}));

// Who is viewing decides whether Share is offered; nobody until a test says so.
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: vi.fn(() => null) }));

// Stub the share dialog to a marker reporting the automation it shares.
vi.mock("@/components/PermissionsModal", () => ({
  PermissionsModal: ({
    automation,
    open,
    onOpenChange,
  }: {
    automation?: SharedAutomation;
    open: boolean;
    onOpenChange: (open: boolean) => void;
  }) =>
    open ? (
      <div
        data-testid="share-dialog-open"
        data-automation-id={automation?.id ?? ""}
        data-session-mode={automation?.sessionMode ?? ""}
      >
        <button type="button" onClick={() => onOpenChange(false)}>
          Close share
        </button>
      </div>
    ) : null,
}));

function task(overrides: Partial<ScheduledTask> = {}): ScheduledTask {
  return {
    id: "st_1",
    name: "Nightly triage",
    prompt: "Triage the inbox and summarize.",
    rrule: "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR;BYHOUR=8;BYMINUTE=0",
    ownerUserId: null,
    agentId: "ag_1",
    timezone: "UTC",
    createdAt: 1,
    updatedAt: 2,
    modelOverride: null,
    reasoningEffort: null,
    permissionMode: null,
    mcpServices: [],
    sessionMode: "new",
    sessionId: null,
    workspace: null,
    hostId: null,
    executionTarget: "connected_host",
    projectId: null,
    state: "active",
    lastRunAt: null,
    lastRunStatus: null,
    lastRunConversationId: null,
    nextRunAt: null,
    ...overrides,
  };
}

function run(overrides: Partial<ScheduledTaskRun> = {}): ScheduledTaskRun {
  return {
    sessionCostUsd: null,
    id: "run_1",
    scheduledTaskId: "st_1",
    status: "succeeded",
    scheduledAt: 1_700_000_000,
    conversationId: null,
    firedAt: 1_700_000_000,
    finishedAt: 1_700_000_102,
    errorCode: null,
    errorDetail: null,
    conversationUpdatedAt: 1_700_000_500,
    conversationStatus: "idle",
    viewerLastSeen: null,
    viewerUnread: null,
    ...overrides,
  };
}

const updateMutate = vi.fn();
const deleteMutate = vi.fn();
const runNowMutate = vi.fn();

const refetchTask = vi.fn();
function setTask(
  data: ScheduledTask | undefined,
  state: { isLoading?: boolean; error?: Error } = {},
) {
  vi.mocked(hooks.useScheduledTask).mockReturnValue({
    data,
    isLoading: state.isLoading ?? false,
    isError: state.error !== undefined,
    error: state.error ?? null,
    refetch: refetchTask,
  } as unknown as ReturnType<typeof hooks.useScheduledTask>);
}

function setRuns(
  runs: ScheduledTaskRun[],
  state: { isLoading?: boolean; isError?: boolean; cached?: boolean } = {},
) {
  vi.mocked(hooks.useScheduledTaskRuns).mockReturnValue({
    data: runs,
    isLoading: state.isLoading ?? false,
    isError: state.isError ?? false,
    // `cached`: data the query held from before this mount, not yet refetched.
    isFetchedAfterMount: !(state.cached ?? false),
  } as unknown as ReturnType<typeof hooks.useScheduledTaskRuns>);
}

beforeEach(() => {
  routeParams = { taskId: "st_1" };
  vi.mocked(useViewerId).mockReturnValue(null);
  vi.mocked(useOptionalLoadedConversations).mockReturnValue(undefined);
  useAvailableAgents.mockImplementation(defaultAgentCatalog);
  sessionSnapshot.mockImplementation(defaultSessionSnapshot);
  navigate.mockReset();
  updateMutate.mockReset();
  deleteMutate.mockReset();
  runNowMutate.mockReset();
  showToast.mockReset();
  resetReadStateForTests();
  seedRunUnreadBaseline.mockReset();
  vi.mocked(hooks.useUpdateScheduledTask).mockReturnValue({
    mutate: updateMutate,
    isPending: false,
  } as unknown as ReturnType<typeof hooks.useUpdateScheduledTask>);
  vi.mocked(hooks.useDeleteScheduledTask).mockReturnValue({
    mutate: deleteMutate,
    isPending: false,
  } as unknown as ReturnType<typeof hooks.useDeleteScheduledTask>);
  vi.mocked(hooks.useRunScheduledTaskNow).mockReturnValue({
    mutate: runNowMutate,
    isPending: false,
  } as unknown as ReturnType<typeof hooks.useRunScheduledTaskNow>);
  setRuns([]);
});

afterEach(cleanup);

/** Reports the current search and how the router last got there (push or replace). */
function LocationProbe() {
  const location = useLocation();
  const navigationType = useNavigationType();
  return (
    <div
      data-testid="location-probe"
      data-search={location.search}
      data-navigation={navigationType}
    />
  );
}

function pageTree(initialEntries?: string[], factory = false) {
  // QueryClient required by other hooks in the tree (useScheduledTask, etc.).
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  if (factory) {
    queryClient.setQueryDefaults([...factoryKeys.slackLinks("1".repeat(32)), "watchers"], {
      staleTime: Infinity,
    });
    queryClient.setQueryData(
      [...factoryKeys.slackLinks("1".repeat(32)), "watchers"],
      [{ id: "2".repeat(32), manager_task_id: "st_1", desired_state: "active" }],
    );
  }
  return (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <MemoryRouter initialEntries={initialEntries}>
          <TaskDetailPage />
          <LocationProbe />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>
  );
}

function renderPage() {
  return render(pageTree());
}

/** Configuration starts collapsed; expand it to assert on saved launch settings. */
function openConfiguration() {
  fireEvent.click(screen.getByRole("button", { name: "Configuration" }));
}

describe("header, prompt, configuration", () => {
  it("shows where a session-based automation's runs start and its additional instructions", () => {
    setTask(task({ prompt: "", sourceSessionId: "conv_copy" }));
    renderPage();

    const startsFrom = screen.getByTestId("task-detail-starts-from");
    expect(startsFrom).toHaveAttribute("href", "/c/conv_copy");
    expect(startsFrom).toHaveTextContent("Weekly rubric copy");
    expect(screen.getByRole("heading", { name: "Additional instructions" })).toBeVisible();
    expect(screen.getByTestId("task-detail-prompt")).toHaveTextContent("None");
  });

  it.each([false, true])(
    "shows only a trigger's instructions, never its template text (header: %s)",
    (withHeader) => {
      const fields = {
        ...emptyTriggerFields("slack"),
        scope: "abc",
        instructions: "Summarize new messages.",
      };
      const sessionLink = "https://example.test/c/CONVERSATION_ID";
      const prompt = withHeader
        ? encodeTriggerPrompt(
            {
              source: "slack",
              ...fields,
              worker: {
                placement: "same_host",
                agentId: null,
                model: "",
                effort: "",
                permissionMode: "",
              },
            },
            { sessionLink },
          )
        : renderTriggerPrompt("slack", fields, { placement: "same_host", sessionLink });
      setTask(task({ prompt, sessionMode: "continue" }));
      renderPage();
      expect(screen.getByRole("heading", { name: "Instructions" })).toBeVisible();
      expect(screen.getByTestId("task-detail-prompt").textContent).toBe("Summarize new messages.");
      expect(screen.queryByRole("button", { name: "System prompt" })).not.toBeInTheDocument();
      expect(screen.queryByText(/This automation watches Slack/)).not.toBeInTheDocument();
      expect(screen.queryByText(/omnigent-trigger/)).not.toBeInTheDocument();
    },
  );

  it.each([
    [
      "edited outside the form",
      "continue",
      (prompt: string) => prompt.replace("Summarize new messages.", "Do nothing."),
    ],
    ["on a task that starts new sessions", "new", (prompt: string) => prompt],
  ] as const)("shows the full prompt for a header %s", (_case, sessionMode, mutate) => {
    const prompt = mutate(
      encodeTriggerPrompt(
        {
          source: "slack",
          ...emptyTriggerFields("slack"),
          scope: "abc",
          instructions: "Summarize new messages.",
          worker: {
            placement: "same_host",
            agentId: null,
            model: "",
            effort: "",
            permissionMode: "",
          },
        },
        { sessionLink: "https://example.test/c/CONVERSATION_ID" },
      ),
    );
    setTask(task({ prompt, sessionMode }));
    renderPage();
    expect(screen.getByRole("heading", { name: "Prompt" })).toBeVisible();
    const shown = screen.getByTestId("task-detail-prompt").textContent ?? "";
    expect(shown).toContain("This automation watches Slack");
    expect(shown).not.toContain("omnigent-trigger");
  });

  it("starts with configuration collapsed and toggles it while keeping run history visible", () => {
    setTask(task({ modelOverride: "opus" }));
    setRuns([run({ sessionCostUsd: 1.23 })]);
    renderPage();
    const toggle = screen.getByRole("button", { name: "Configuration" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("task-detail-model")).not.toBeInTheDocument();
    expect(screen.getByTestId("run-cost")).toBeVisible();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("task-detail-model")).toHaveTextContent("Opus");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("task-detail-model")).not.toBeInTheDocument();
    expect(screen.getByTestId("run-cost")).toBeVisible();
  });

  it("renders the title, prompt, schedule, and agent/host config", () => {
    setTask(task());
    renderPage();
    openConfiguration();
    expect(screen.getByTestId("task-detail-title")).toHaveTextContent("Nightly triage");
    expect(document.title).toBe("Nightly triage · Automations");
    expect(screen.getByTestId("task-detail-prompt")).toHaveTextContent(
      "Triage the inbox and summarize.",
    );
    expect(screen.queryByRole("button", { name: "System prompt" })).not.toBeInTheDocument();
    expect(screen.getByTestId("task-detail-schedule").textContent).toContain("Weekdays at 8:00 AM");
    expect(screen.getByTestId("task-detail-agent")).toHaveTextContent("Polly");
    // Null hostId → resolve-at-fire label, not blank.
    expect(screen.getByTestId("task-detail-host")).toHaveTextContent("Most recently active host");
    expect(screen.getByTestId("task-detail-state-pill")).toHaveTextContent("Active");
    for (const field of ["model", "effort", "permission"]) {
      expect(screen.getByTestId(`task-detail-${field}`)).toHaveTextContent("Agent default");
    }
    expect(screen.getByTestId("task-detail-session-mode")).toHaveTextContent(
      "New session each run",
    );
    expect(screen.getByTestId("task-detail-workspace")).toHaveTextContent("Host home directory");
    expect(screen.getByTestId("task-detail-timezone")).toHaveTextContent("UTC");
    expect(screen.getByTestId("task-detail-cost-limit")).toHaveTextContent("No limit");
    // Retries are listed only when they are on.
    expect(screen.queryByTestId("task-detail-retries")).not.toBeInTheDocument();
    expect(screen.queryByTestId("task-detail-overlap")).not.toBeInTheDocument();
  });

  it("shows saved launch settings and the continued session configuration", () => {
    useAvailableAgents.mockReturnValue({
      data: [{ ...defaultAgentCatalog().data[0], harness: "claude-native" }],
    });
    setTask(
      task({
        modelOverride: "opus",
        reasoningEffort: "high",
        permissionMode: "acceptEdits",
        sessionMode: "continue",
        sessionId: "c_1",
        workspace: "/work/inbox",
        projectId: "proj_1",
        timezone: "America/Los_Angeles",
        maxCostUsd: 2.5,
        maxRetries: 2,
        overlapMode: "skip",
      }),
    );
    renderPage();
    openConfiguration();
    expect(screen.getByTestId("task-detail-model")).toHaveTextContent("Opus");
    expect(screen.getByTestId("task-detail-effort")).toHaveTextContent("High");
    expect(screen.getByTestId("task-detail-permission")).toHaveTextContent("Accept edits");
    expect(screen.getByTestId("task-detail-session-mode")).toHaveTextContent(
      "Continue in the same session",
    );
    expect(screen.getByTestId("task-detail-workspace")).toHaveTextContent("/work/inbox");
    expect(screen.getByTestId("task-detail-project")).toHaveTextContent("Inbox");
    expect(screen.getByTestId("task-detail-timezone")).toHaveTextContent("America/Los_Angeles");
    expect(screen.getByTestId("task-detail-cost-limit")).toHaveTextContent("$2.50");
    expect(screen.getByTestId("task-detail-retries")).toHaveTextContent("2 retries");
    expect(screen.getByTestId("task-detail-overlap")).toHaveTextContent("Skip it");
    expect(screen.getByText(/saved launch settings/)).toBeInTheDocument();
  });

  it("preserves unknown settings and distinguishes Manual from an unset permission mode", () => {
    useAvailableAgents.mockReturnValue({
      data: [{ ...defaultAgentCatalog().data[0], harness: "claude-native" }],
    });
    setTask(
      task({
        modelOverride: "custom-model",
        reasoningEffort: "xhigh",
        permissionMode: "default",
        projectId: "missing-project",
      }),
    );
    renderPage();
    openConfiguration();
    expect(screen.getByTestId("task-detail-model")).toHaveTextContent("custom-model");
    expect(screen.getByTestId("task-detail-effort")).toHaveTextContent("xHigh");
    expect(screen.getByTestId("task-detail-permission")).toHaveTextContent("Manual");
    expect(screen.getByTestId("task-detail-project")).toHaveTextContent("missing-project");
  });

  it.each(["running", "succeeded"] as const)(
    "shows current session approvals for a %s run",
    (status) => {
      setTask(task());
      setRuns([run({ status, conversationId: "conv_approval", conversationPendingApprovals: 2 })]);
      renderPage();
      expect(screen.getByTestId("run-pending-approval")).toHaveTextContent(
        "Session needs approval",
      );
      expect(screen.getByTestId("run-open")).toHaveAttribute("href", "/c/conv_approval");
      expect(screen.queryByTestId("run-status-label")).not.toBeInTheDocument();
    },
  );

  it.each([
    ["codex-native", "default", "Agent default"],
    ["cursor-native", "default", "Agent default"],
    ["antigravity-native", "default", "Agent default"],
    ["native-codex", "read-only", "Read Only"],
    ["cursor-native", "auto-review", "Auto-review"],
    ["antigravity-native", "skip", "Skip permissions"],
    ["codex-native", "future-mode", "future-mode"],
    [null, "default", "default"],
    [null, "acceptEdits", "acceptEdits"],
  ])("uses %s permission semantics for %s", (harness, permissionMode, label) => {
    useAvailableAgents.mockReturnValue({
      data: [{ ...defaultAgentCatalog().data[0], harness }],
    });
    setTask(task({ permissionMode }));
    renderPage();
    openConfiguration();
    expect(screen.getByTestId("task-detail-permission").textContent).toBe(label);
  });

  it("keeps the task's agent in the catalog when another agent shares its name", () => {
    // The catalog merges agents by name and keeps a pinned id; without the pin
    // a session's same-named copy wins and the task's own agent drops out.
    useAvailableAgents.mockImplementation((options) => ({
      data: options?.pinnedAgentIds?.includes("ag_1")
        ? [{ id: "ag_1", name: "polly", display_name: "Polly", harness: null }]
        : [
            {
              id: "ag_session_copy",
              name: "polly",
              display_name: "Polly (session copy)",
              harness: null,
            },
          ],
    }));
    setTask(task({ agentId: "ag_1" }));
    renderPage();
    openConfiguration();
    expect(screen.getByTestId("task-detail-agent")).toHaveTextContent(/^Polly$/);
  });

  it("names the sandbox for a task that runs in a new sandbox each time", () => {
    setTask(task({ executionTarget: "managed_sandbox" }));
    renderPage();
    openConfiguration();
    expect(screen.getByTestId("task-detail-host")).toHaveTextContent("New Sandbox");
    expect(screen.getByTestId("task-detail-workspace")).toHaveTextContent("Sandbox default");
  });

  it("resolves a pinned host id to its name", () => {
    setTask(task({ hostId: "h_1" }));
    renderPage();
    openConfiguration();
    expect(screen.getByTestId("task-detail-host")).toHaveTextContent("My Laptop");
  });

  it("shows a Paused pill and a resume affordance for a paused task", () => {
    setTask(task({ state: "paused" }));
    renderPage();
    expect(screen.getByTestId("task-detail-state-pill")).toHaveTextContent("Paused");
    const toggle = screen.getByTestId("task-detail-pause-toggle");
    // The toggle is a Switch (role="switch"), OFF (unchecked) when paused.
    expect(toggle).toHaveAttribute("role", "switch");
    expect(toggle).toHaveAttribute("aria-label", "Resume automation");
    expect(toggle).toHaveAttribute("aria-checked", "false");
  });

  it("the active-state toggle Switch is ON for an active task", () => {
    setTask(task({ state: "active" }));
    renderPage();
    const toggle = screen.getByTestId("task-detail-pause-toggle");
    expect(toggle).toHaveAttribute("role", "switch");
    expect(toggle).toHaveAttribute("aria-label", "Pause automation");
    expect(toggle).toHaveAttribute("aria-checked", "true");
  });
});

describe("loading / not-found states", () => {
  it("renders a spinner while loading", () => {
    setTask(undefined, { isLoading: true });
    renderPage();
    expect(screen.getByTestId("task-detail-loading")).toBeInTheDocument();
    expect(document.title).toBe("Automations");
  });

  it("renders a friendly not-found with a back link when the task 404s", () => {
    setTask(undefined, { error: new ScheduledTaskApiError("not found", 404, "not_found") });
    renderPage();
    expect(screen.getByTestId("task-detail-not-found")).toBeInTheDocument();
    expect(screen.getByTestId("task-detail-back")).toBeInTheDocument();
  });

  it("offers a retry, not a not-found, when loading the task fails for another reason", () => {
    refetchTask.mockReset();
    setTask(undefined, { error: new ScheduledTaskApiError("unavailable", 503, null) });
    renderPage();
    expect(screen.queryByTestId("task-detail-not-found")).toBeNull();
    expect(screen.getByTestId("task-detail-load-error")).toHaveTextContent(
      "Couldn’t load this automation.",
    );
    fireEvent.click(screen.getByTestId("task-detail-retry"));
    expect(refetchTask).toHaveBeenCalledOnce();
  });
});

describe("header actions", () => {
  it.each([{ isLoading: true }, { cached: true }, { isError: true }])(
    "can trigger before history is ready without highlighting old history: %j",
    (state) => {
      setTask(task());
      setRuns([], state);
      runNowMutate.mockImplementation(
        (_id: string, opts?: { onSuccess?: (runId: string) => void }) => opts?.onSuccess?.("new"),
      );
      const { rerender, container } = renderPage();
      const button = screen.getByTestId("task-detail-run-now");
      expect(button).not.toBeDisabled();
      fireEvent.click(button);
      expect(runNowMutate).toHaveBeenCalledOnce();

      const oldRun = run({ id: "old" });
      setRuns([oldRun]);
      rerender(pageTree());
      expect(container.querySelector(".animate-message-highlight")).toBeNull();
    },
  );

  it("confirms Run now on an older server without highlighting a guessed row", () => {
    runNowMutate.mockImplementation((_id: string, opts?: { onSuccess?: (runId: null) => void }) =>
      opts?.onSuccess?.(null),
    );
    setTask(task());
    const { rerender, container } = renderPage();
    fireEvent.click(screen.getByTestId("task-detail-run-now"));
    expect(showToast).toHaveBeenCalledWith("Run triggered, it will start shortly");
    setRuns([run({ id: "unknown" })]);
    rerender(pageTree());
    expect(container.querySelector(".animate-message-highlight")).toBeNull();
  });

  it("Run now shows error toast on a generic (non-409) failure", () => {
    runNowMutate.mockImplementation(
      (_id: string, opts?: { onSuccess?: () => void; onError?: (err: unknown) => void }) =>
        opts?.onError?.(new ScheduledTaskApiError("server error", 503, null)),
    );
    setTask(task());
    renderPage();
    fireEvent.click(screen.getByTestId("task-detail-run-now"));
    expect(showToast).toHaveBeenCalledWith("Couldn't start the run");
  });

  it("Run now shows 'already in progress' toast for a 409 (overlap guard hit)", () => {
    runNowMutate.mockImplementation(
      (_id: string, opts?: { onSuccess?: () => void; onError?: (err: unknown) => void }) =>
        opts?.onError?.(new ScheduledTaskApiError("conflict", 409, "CONFLICT")),
    );
    setTask(task());
    renderPage();
    fireEvent.click(screen.getByTestId("task-detail-run-now"));
    expect(showToast).toHaveBeenCalledWith("This run is already in progress");
  });

  it("Run now button shows spinner + 'In progress' while pending and re-enables after", () => {
    // Simulate a pending mutation (isPending=true while it hasn't resolved).
    vi.mocked(hooks.useRunScheduledTaskNow).mockReturnValue({
      mutate: runNowMutate,
      isPending: true,
    } as unknown as ReturnType<typeof hooks.useRunScheduledTaskNow>);
    setTask(task());
    renderPage();
    const btn = screen.getByTestId("task-detail-run-now");
    // Button is disabled while pending (busy includes runNowMutation.isPending).
    expect(btn).toBeDisabled();
    // Shows "In progress" text (not "Run now").
    expect(btn).toHaveTextContent("In progress");
    expect(btn.querySelector(".animate-spin")).not.toBeNull();

    // Once the mutation resolves (isPending=false), button re-enables with "Run now".
    vi.mocked(hooks.useRunScheduledTaskNow).mockReturnValue({
      mutate: runNowMutate,
      isPending: false,
    } as unknown as ReturnType<typeof hooks.useRunScheduledTaskNow>);
    // Re-render by re-calling renderPage on a fresh DOM is awkward; just check the
    // idle state in a separate render.
    cleanup();
    renderPage();
    const idleBtn = screen.getByTestId("task-detail-run-now");
    expect(idleBtn).not.toBeDisabled();
    expect(idleBtn).toHaveTextContent("Run now");
    expect(idleBtn.querySelector(".animate-spin")).toBeNull();
  });

  it("Run now button stays 'In progress' after 202 until a new run row appears", async () => {
    // Start with empty runs so preFireNewestId = null.
    setTask(task());
    setRuns([]);
    runNowMutate.mockImplementation(
      (_id: string, opts?: { onSuccess?: () => void; onError?: (err: unknown) => void }) =>
        opts?.onSuccess?.(),
    );
    const { rerender } = renderPage();

    const btn = screen.getByTestId("task-detail-run-now");
    await act(async () => {
      fireEvent.click(btn);
    });

    // After onSuccess fires, button is in "In progress" state (awaitingRunRow=true).
    expect(btn).toBeDisabled();
    expect(btn).toHaveTextContent("In progress");

    // Simulate the accelerated poll delivering a new run row.
    setRuns([run({ id: "run_new", status: "running", conversationId: "c_new" })]);
    await act(async () => {
      rerender(
        <QueryClientProvider
          client={new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })}
        >
          <TooltipProvider>
            <MemoryRouter>
              <TaskDetailPage />
            </MemoryRouter>
          </TooltipProvider>
        </QueryClientProvider>,
      );
    });

    // New row appeared (id changed) → flag cleared → button re-enables.
    expect(btn).not.toBeDisabled();
    expect(btn).toHaveTextContent("Run now");
  });

  it("Run now button re-enables after 20s safety cap if no row arrives", async () => {
    vi.useFakeTimers();
    try {
      setTask(task());
      setRuns([]);
      runNowMutate.mockImplementation(
        (_id: string, opts?: { onSuccess?: () => void; onError?: (err: unknown) => void }) =>
          opts?.onSuccess?.(),
      );
      renderPage();
      const btn = screen.getByTestId("task-detail-run-now");
      await act(async () => {
        fireEvent.click(btn);
      });
      expect(btn).toBeDisabled();
      expect(btn).toHaveTextContent("In progress");

      // Advance past the 20s safety cap.
      await act(async () => {
        vi.advanceTimersByTime(20_001);
      });
      expect(btn).not.toBeDisabled();
      expect(btn).toHaveTextContent("Run now");
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    { conversationId: null, delay: 0 },
    { conversationId: "c_new", delay: 30_000 },
  ])(
    "briefly highlights a new run with $conversationId after $delay ms",
    ({ conversationId, delay }) => {
      vi.useFakeTimers();
      try {
        const oldRun = run({ id: "run_old", conversationId: null });
        setTask(task());
        setRuns([oldRun]);
        runNowMutate.mockImplementation(
          (_id: string, opts?: { onSuccess?: (runId: string) => void }) =>
            opts?.onSuccess?.("run_new"),
        );
        const { rerender, container } = renderPage();
        const highlighted = () =>
          container.querySelectorAll<HTMLElement>(".animate-message-highlight");
        expect(highlighted()).toHaveLength(0);
        fireEvent.click(screen.getByTestId("task-detail-run-now"));
        act(() => vi.advanceTimersByTime(delay));
        expect(highlighted()).toHaveLength(0);

        const newRun = run({ id: "run_new", status: "running", conversationId });
        const unrelatedRun = run({ id: "scheduled_elsewhere" });
        setRuns([unrelatedRun, oldRun]);
        rerender(pageTree());
        expect(highlighted()).toHaveLength(0);
        setRuns([unrelatedRun, newRun, oldRun]);
        rerender(pageTree());
        expect(highlighted()).toHaveLength(1);
        expect(screen.getAllByTestId("task-detail-run")[1]).toBe(highlighted()[0]);
        expect(highlighted()[0]).toHaveStyle({ animationDuration: "3000ms" });
        const highlightedRow = highlighted()[0];

        act(() => vi.advanceTimersByTime(1_500));
        setRuns([{ ...newRun, status: "succeeded", conversationId: "c_new" }, oldRun]);
        rerender(pageTree());
        expect(highlighted()).toHaveLength(1);
        expect(highlighted()[0]).toBe(highlightedRow);
        expect(within(highlightedRow).getByTestId("run-open")).toHaveAttribute("href", "/c/c_new");
        act(() => vi.advanceTimersByTime(1_500));
        expect(highlighted()).toHaveLength(0);
        setRuns([{ ...newRun, status: "succeeded" }, oldRun]);
        rerender(pageTree());
        expect(highlighted()).toHaveLength(0);

        // Opening a different task must not carry over the pending highlight.
        if (delay === 0) {
          fireEvent.click(screen.getByTestId("task-detail-run-now"));
          routeParams = { taskId: "st_2" };
          setTask(task({ id: "st_2" }));
          setRuns([run({ id: "other_task_run" })]);
          rerender(pageTree());
          expect(highlighted()).toHaveLength(0);
          routeParams = { taskId: "st_1" };
          setTask(task());
          setRuns([newRun]);
          rerender(pageTree());
          expect(highlighted()).toHaveLength(0);
        }
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each(["expired", "failed retry"])(
    "does not highlight even a matching run after %s tracking",
    (reason) => {
      vi.useFakeTimers();
      try {
        setTask(task());
        setRuns([]);
        runNowMutate.mockImplementation(
          (_id: string, opts?: { onSuccess?: (runId: string) => void }) =>
            opts?.onSuccess?.("run_new"),
        );
        const { rerender, container } = renderPage();
        const button = screen.getByTestId("task-detail-run-now");
        fireEvent.click(button);
        act(() => vi.advanceTimersByTime(reason === "expired" ? 120_000 : 30_000));
        if (reason === "failed retry") {
          runNowMutate.mockImplementation(
            (_id: string, opts?: { onError?: (error: Error) => void }) =>
              opts?.onError?.(new Error("failed")),
          );
          fireEvent.click(button);
          expect(runNowMutate).toHaveBeenCalledTimes(2);
          expect(showToast).toHaveBeenCalledWith("Couldn't start the run");
        }
        setRuns([run({ id: "run_new" })]);
        rerender(pageTree());
        expect(container.querySelector(".animate-message-highlight")).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("toggling the Switch off pauses an active task (update to paused)", () => {
    setTask(task({ state: "active" }));
    renderPage();
    // Clicking the Switch fires onCheckedChange → handlePauseToggle.
    fireEvent.click(screen.getByTestId("task-detail-pause-toggle"));
    expect(updateMutate).toHaveBeenCalledWith(
      { id: "st_1", input: { state: "paused" } },
      expect.anything(),
    );
  });

  it("toggling the Switch on resumes a paused task (update to active)", () => {
    setTask(task({ state: "paused" }));
    renderPage();
    fireEvent.click(screen.getByTestId("task-detail-pause-toggle"));
    expect(updateMutate).toHaveBeenCalledWith(
      { id: "st_1", input: { state: "active" } },
      expect.anything(),
    );
  });

  it.each([
    [
      "pause",
      "active",
      "update",
      "Couldn't pause the automation: rate limited. Try again shortly.",
    ],
    [
      "delete",
      "active",
      "delete",
      "Couldn't delete the automation: rate limited. Try again shortly.",
    ],
  ])("a %s the server refuses says so", (_action, state, mutation, message) => {
    setTask(task({ state: state as "active" }));
    const mutate = mutation === "update" ? updateMutate : deleteMutate;
    mutate.mockImplementation((_vars: unknown, opts?: { onError?: (err: unknown) => void }) =>
      opts?.onError?.(new ScheduledTaskApiError("Too many requests", 429, "rate_limited")),
    );
    renderPage();
    fireEvent.click(
      screen.getByTestId(mutation === "update" ? "task-detail-pause-toggle" : "task-detail-delete"),
    );
    expect(showToast).toHaveBeenCalledWith(message, expect.anything());
  });

  // An automation that starts from a session deletes right away, like any other.
  it.each([
    ["", null],
    [" that starts from a session", "conv_copy"],
  ])(
    "delete of an automation%s fires the mutation and navigates back to the list on success",
    (_kind, sourceSessionId) => {
      setTask(task({ sourceSessionId }));
      // Make the delete mutation invoke its onSuccess callback synchronously.
      deleteMutate.mockImplementation((_id: string, opts?: { onSuccess?: () => void }) =>
        opts?.onSuccess?.(),
      );
      renderPage();
      fireEvent.click(screen.getByTestId("task-detail-delete"));
      expect(deleteMutate).toHaveBeenCalledWith(
        "st_1",
        expect.objectContaining({ onSuccess: expect.any(Function) }),
      );
      expect(navigate).toHaveBeenCalledWith("/tasks");
    },
  );

  it("offers the header's actions in ⌘K with quick_pick_palette on, running the same handlers", () => {
    setTask(task({ state: "active" }));
    const info = { ...SERVER_INFO_OFFLINE_FALLBACK, features: { quick_pick_palette: true } };
    render(<CapabilitiesProvider info={info}>{pageTree()}</CapabilitiesProvider>);
    const command = (label: string) =>
      Object.values(usePaletteCommandsStore.getState().groups)
        .flatMap((group) => group.commands)
        .find((candidate) => candidate.label === label)!;
    act(() => command("Pause automation").run());
    expect(updateMutate).toHaveBeenCalledWith(
      { id: "st_1", input: { state: "paused" } },
      expect.anything(),
    );
    act(() => command("Edit automation…").run());
    expect(screen.getByTestId("edit-dialog-open")).toHaveAttribute("data-editing-id", "st_1");
    usePaletteCommandsStore.setState({ groups: {} });
  });

  it("edit opens the reused create dialog in edit mode", () => {
    setTask(task());
    renderPage();
    expect(screen.queryByTestId("edit-dialog-open")).toBeNull();
    fireEvent.click(screen.getByTestId("task-detail-edit"));
    expect(screen.getByTestId("edit-dialog-open")).toHaveAttribute("data-editing-id", "st_1");
    // A trigger edit can render a new source's template, whose workers post this link.
    expect(screen.getByTestId("edit-dialog-open")).toHaveAttribute(
      "data-session-link",
      `${window.location.origin}/c/CONVERSATION_ID`,
    );
  });
});

describe("sharing", () => {
  const sharingInfo: ServerInfo = { ...SERVER_INFO_OFFLINE_FALLBACK, scheduled_task_sharing: true };

  function renderSharingPage(
    info: ServerInfo,
    entry = "/tasks/st_1",
    overrides: Partial<ScheduledTask> = {},
  ) {
    setTask(task({ ownerUserId: "alice@example.com", sessionMode: "continue", ...overrides }));
    render(<CapabilitiesProvider info={info}>{pageTree([entry])}</CapabilitiesProvider>);
  }

  it.each([
    ["the owner", sharingInfo, "alice@example.com", true],
    ["another user", sharingInfo, "bob@example.com", false],
    [
      "a server that cannot share automations",
      SERVER_INFO_OFFLINE_FALLBACK,
      "alice@example.com",
      false,
    ],
  ])("offers Share to %s", (_label, info, viewerId, offered) => {
    vi.mocked(useViewerId).mockReturnValue(viewerId);
    renderSharingPage(info);
    expect(screen.queryByTestId("task-detail-share") !== null).toBe(offered);
  });

  // An older server sends no `shareable`.
  it.each([
    ["shareable", { shareable: true }],
    ["from an older server", {}],
  ])("opens the share dialog for this automation (%s)", (_label, overrides) => {
    vi.mocked(useViewerId).mockReturnValue("alice@example.com");
    renderSharingPage(sharingInfo, "/tasks/st_1", overrides);
    expect(screen.queryByTestId("share-dialog-open")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Share automation" }));

    const dialog = screen.getByTestId("share-dialog-open");
    expect(dialog).toHaveAttribute("data-automation-id", "st_1");
    expect(dialog).toHaveAttribute("data-session-mode", "continue");
    fireEvent.click(screen.getByRole("button", { name: "Close share" }));
    expect(screen.queryByTestId("share-dialog-open")).toBeNull();
  });

  it("opens the share dialog from a session's link and replaces the request on close", () => {
    vi.mocked(useViewerId).mockReturnValue("alice@example.com");
    renderSharingPage(sharingInfo, "/tasks/st_1?share=1");

    expect(screen.getByTestId("share-dialog-open")).toHaveAttribute("data-automation-id", "st_1");
    fireEvent.click(screen.getByRole("button", { name: "Close share" }));
    expect(screen.queryByTestId("share-dialog-open")).toBeNull();
    // Replaced, not pushed: Back leaves the page instead of reopening the dialog.
    const probe = screen.getByTestId("location-probe");
    expect(probe).toHaveAttribute("data-search", "");
    expect(probe).toHaveAttribute("data-navigation", "REPLACE");
  });

  it.each([
    ["the viewer cannot share", sharingInfo, "bob@example.com", {}],
    ["sharing is off", { ...sharingInfo, sharing_mode: "off" as const }, "alice@example.com", {}],
    ["the automation is legacy", sharingInfo, "alice@example.com", { shareable: false }],
  ])("ignores the link's request when %s", (_label, info, viewerId, overrides) => {
    vi.mocked(useViewerId).mockReturnValue(viewerId);
    renderSharingPage(info, "/tasks/st_1?share=1", overrides);
    expect(screen.queryByTestId("share-dialog-open")).toBeNull();
  });

  const SHARING_OFF = "Sharing has been disabled for this Omnigent server.";
  const LEGACY = "This is a legacy automation. Recreate it to share it.";
  it.each([
    ["while sharing is off", "off" as const, true, SHARING_OFF],
    ["on a legacy automation", undefined, false, LEGACY],
    // Sharing off wins.
    ["on a legacy automation while sharing is off", "off" as const, false, SHARING_OFF],
  ])("disables Share with its reason %s", async (_label, sharingMode, shareable, reason) => {
    vi.mocked(useViewerId).mockReturnValue("alice@example.com");
    renderSharingPage(
      { ...sharingInfo, ...(sharingMode && { sharing_mode: sharingMode }) },
      "/tasks/st_1",
      { shareable },
    );

    const share = screen.getByRole("button", { name: "Share automation" });
    expect(share).toBeDisabled();
    const wrapper = screen.getByLabelText(`Share automation disabled: ${reason}`);
    expect(wrapper).toContainElement(share);
    fireEvent.focus(wrapper);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
    fireEvent.click(share);
    expect(screen.queryByTestId("share-dialog-open")).toBeNull();
  });
});

describe("an automation shared with the viewer", () => {
  const sharingInfo: ServerInfo = {
    ...SERVER_INFO_OFFLINE_FALLBACK,
    scheduled_task_sharing: true,
    features: { workflows: true },
  };
  const sharedTask = (overrides: Partial<ScheduledTask> = {}) =>
    task({
      ownerUserId: "alice@example.com",
      viewerRole: "viewer",
      ownerDisplayName: "Alice",
      hostId: "h_owner",
      projectId: "proj_owner",
      ...overrides,
    });

  function renderShared(data: ScheduledTask, entry = "/tasks/st_1") {
    vi.mocked(useViewerId).mockReturnValue("bob@example.com");
    setTask(data);
    render(<CapabilitiesProvider info={sharingInfo}>{pageTree([entry])}</CapabilitiesProvider>);
  }

  it("names its owner and shows every change disabled with why", () => {
    renderShared(sharedTask(), "/tasks/st_1?share=1");
    expect(screen.getByTestId("task-detail-owner")).toHaveTextContent("Shared by Alice");
    const controls: [string, string][] = [
      ["Share automation", "Only the automation's owner can share it."],
      ["Edit automation", "Only the automation's owner can edit it."],
      ["Delete automation", "Only the automation's owner can delete it."],
      ["Run now", "Only the automation's owner can run it."],
      ["Pause automation", "Only the automation's owner can pause it."],
    ];
    for (const [label, reason] of controls) {
      const wrapper = screen.getByRole("group", { name: label });
      expect(wrapper).toHaveAttribute("aria-disabled", "true");
      const control = within(wrapper).getByRole(label === "Pause automation" ? "switch" : "button");
      expect(control).toBeDisabled();
      fireEvent.click(control);
      fireEvent.focus(wrapper);
      expect(screen.getByRole("tooltip")).toHaveTextContent(reason);
      fireEvent.blur(wrapper);
    }
    expect(updateMutate).not.toHaveBeenCalled();
    expect(deleteMutate).not.toHaveBeenCalled();
    expect(runNowMutate).not.toHaveBeenCalled();
    expect(screen.queryByTestId("edit-dialog-open")).toBeNull();
    // A share link the owner would follow opens nothing for a viewer.
    expect(screen.queryByTestId("share-dialog-open")).toBeNull();
  });

  it("says Resume on a paused automation", () => {
    renderShared(sharedTask({ state: "paused" }));
    expect(screen.getByRole("group", { name: "Resume automation" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("keeps the owner's host, project and source session private", () => {
    renderShared(sharedTask({ sourceSessionId: "conv_copy" }));
    expect(screen.getByTestId("task-detail-starts-from")).toHaveTextContent(
      "Each run starts with a copy of a session the owner chose.",
    );
    expect(screen.queryByRole("link", { name: "Weekly rubric copy" })).toBeNull();
    openConfiguration();
    expect(screen.getByTestId("task-detail-host")).toHaveTextContent("The owner's host");
    expect(screen.queryByTestId("task-detail-project")).toBeNull();
  });

  it("groups runs in the owner's continued session without its title or cost", () => {
    setRuns([
      run({ id: "run_2", conversationId: "c_owner", conversationStatus: null }),
      run({ id: "run_1", conversationId: "c_owner", conversationStatus: null }),
    ]);
    renderShared(sharedTask({ sessionMode: "continue", sessionId: "c_owner" }));
    const header = screen.getByTestId("run-session-group-open");
    expect(header).toHaveAttribute("href", "/c/c_owner");
    expect(header).toHaveTextContent("Continued session");
    expect(header).not.toHaveTextContent("Weekly rubric copy");
    expect(screen.queryByTestId("run-session-group-cost")).toBeNull();
    expect(
      within(screen.getByRole("list", { name: "Runs in Continued session" })).getAllByTestId(
        "task-detail-run",
      ),
    ).toHaveLength(2);
  });

  it("lists each run's outcome without its session's data or tasks", () => {
    const steps: ScheduledTaskRunSteps = {
      runId: "run_1",
      planId: "plan_1",
      planGraphRevision: "graph-0",
      isCurrent: true,
      workflowId: "9".repeat(32),
      planName: "Triage",
      steps: [
        { id: "explore", name: "Explore", goal: null, depends_on: [] },
        { id: "fix", name: "Fix", goal: null, depends_on: ["explore"] },
      ],
      statuses: [],
    };
    // The server leaves every session field of a viewer's runs empty.
    const withoutSession = {
      conversationUpdatedAt: null,
      conversationStatus: null,
      viewerLastSeen: null,
      viewerUnread: null,
      sessionCostUsd: null,
      conversationPendingApprovals: 0,
      errorDetail: null,
    };
    setRuns([
      run({ id: "run_1", conversationId: "c_9", ...withoutSession }),
      run({
        id: "run_2",
        status: "failed",
        errorCode: "runner_start_failed",
        conversationId: "c_7",
        ...withoutSession,
      }),
      run({ id: "run_3", status: "skipped", errorCode: "no_online_host", ...withoutSession }),
    ]);
    // Even a session the viewer flagged unread shows no dot on its run.
    markConversationUnread("c_9", 1_700_000_500);
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(new Map([["run_1", steps]]));
    renderShared(sharedTask());

    expect(hooks.useScheduledTaskRunSteps).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      false,
    );
    const [succeeded, failed, skipped] = screen.getAllByTestId("task-detail-run");
    expect(within(succeeded!).getByTestId("run-open")).toHaveAttribute("href", "/c/c_9");
    expect(succeeded).toHaveAttribute("data-run-unread", "false");
    expect(within(succeeded!).getByTestId("run-status-dot")).toHaveAttribute(
      "data-run-icon",
      "read",
    );
    expect(within(failed!).getByTestId("run-open")).toHaveAttribute("href", "/c/c_7");
    expect(within(failed!).getByTestId("run-failure")).toHaveTextContent(
      "Runner · The agent didn't start.",
    );
    expect(within(skipped!).getByTestId("run-failure")).toHaveTextContent(
      "Host · None of your hosts was online.",
    );
    for (const testId of [
      "run-cost",
      "run-pending-approval",
      "run-failure-detail",
      "run-status-label",
      "tasks-progress-segment",
      "run-graph-button",
    ]) {
      expect(screen.queryByTestId(testId)).toBeNull();
    }

    // The owner's same row shows its tasks and their controls.
    cleanup();
    vi.mocked(useViewerId).mockReturnValue("alice@example.com");
    setTask(sharedTask({ viewerRole: "owner", ownerDisplayName: null }));
    setRuns([run({ id: "run_1", status: "succeeded", conversationId: "c_9" })]);
    render(<CapabilitiesProvider info={sharingInfo}>{pageTree()}</CapabilitiesProvider>);
    expect(hooks.useScheduledTaskRunSteps).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      true,
    );
    const ownersRow = screen.getByTestId("task-detail-run");
    expect(within(ownersRow).getAllByTestId("tasks-progress-segment")).toHaveLength(2);
    expect(within(ownersRow).getByTestId("plan-continue")).toBeInTheDocument();
    expect(within(ownersRow).getByTestId("run-workflow-button")).toBeInTheDocument();
    expect(screen.queryByTestId("task-detail-owner")).toBeNull();
  });
});

describe("run history", () => {
  it.each([
    [1.234, "$1.23"],
    [0, "$0.00"],
    [0.001, "<$0.01"],
    [null, null],
  ])(
    "renders the cost %s of a run's own session without inventing missing costs",
    (cost, label) => {
      setTask(task());
      setRuns([run({ conversationId: "c_1", sessionCostUsd: cost })]);
      renderPage();
      expect(screen.getByTestId("run-duration")).toHaveTextContent("1m 42s");
      if (label === null) expect(screen.queryByTestId("run-cost")).toBeNull();
      else expect(screen.getByTestId("run-cost").textContent).toBe(label);
      expect(screen.queryByTestId("run-session-group")).toBeNull();
    },
  );

  it("says a running run's own session cost is still growing", () => {
    setTask(task());
    setRuns([
      run({ status: "running", conversationId: "c_1", finishedAt: null, sessionCostUsd: 0.84 }),
    ]);
    renderPage();
    expect(screen.getByTestId("run-cost").textContent).toBe("$0.84 so far");
    expect(screen.getByTestId("run-status-label")).toHaveTextContent("Running");
  });

  it("lists runs sharing a session under it, with the session's total once", () => {
    setTask(task({ sessionMode: "continue", sessionId: "c_1" }));
    setRuns([
      run({
        id: "run_3",
        conversationId: "c_1",
        conversationStatus: "running",
        sessionCostUsd: 66.24,
      }),
      run({ id: "run_2", conversationId: "c_2", sessionCostUsd: 3 }),
      run({
        id: "run_1",
        status: "failed",
        errorCode: "launch_failed",
        conversationId: "c_1",
        conversationStatus: null,
        sessionCostUsd: 66.24,
      }),
    ]);
    renderPage();

    // The group takes its newest run's place, ahead of the older run with its own session.
    const [group, ownSession] = Array.from(screen.getByTestId("task-detail-runs").children);
    expect(group).toHaveAttribute("data-testid", "run-session-group");
    const header = within(group as HTMLElement).getByTestId("run-session-group-open");
    expect(header).toHaveAttribute("href", "/c/c_1");
    expect(header).toHaveTextContent("Weekly rubric copy");
    expect(screen.getByTestId("run-session-group-cost").textContent).toBe("$66.24 total");
    const grouped = within(screen.getByRole("list", { name: "Runs in Weekly rubric copy" }));
    expect(
      grouped.getAllByTestId("task-detail-run").map((row) => row.getAttribute("data-run-status")),
    ).toEqual(["succeeded", "failed"]);
    expect(grouped.getByTestId("run-status-label")).toHaveTextContent("Session running");
    // The session's runs, the failed one included, show no total of their own.
    expect(grouped.queryByTestId("run-cost")).toBeNull();
    expect(ownSession).toHaveAttribute("data-testid", "task-detail-run");
    expect(within(ownSession as HTMLElement).getByTestId("run-cost").textContent).toBe("$3.00");
    expect(screen.queryByText(/Runs sharing a session/)).toBeNull();
  });

  it("keeps a session's runs usable when its snapshot and cost are unavailable", () => {
    sessionSnapshot.mockReturnValue(null);
    setTask(task({ sessionMode: "continue", sessionId: "c_1" }));
    setRuns([
      run({ id: "run_2", conversationId: "c_1" }),
      run({ id: "run_1", status: "failed", errorCode: "launch_failed", conversationId: "c_1" }),
    ]);
    renderPage();

    const header = screen.getByTestId("run-session-group-open");
    expect(header).toHaveAttribute("href", "/c/c_1");
    expect(header).toHaveTextContent("Continued session");
    expect(screen.queryByTestId("run-session-group-cost")).toBeNull();
    const rows = within(
      screen.getByRole("list", { name: "Runs in Continued session" }),
    ).getAllByTestId("task-detail-run");
    expect(rows.map((row) => within(row).getByTestId("run-open").getAttribute("href"))).toEqual([
      "/c/c_1",
      "/c/c_1",
    ]);
    expect(within(rows[1]!).getByTestId("run-failure")).toHaveTextContent(
      "Launch · The agent session failed to launch.",
    );
    expect(screen.queryByTestId("run-cost")).toBeNull();
  });

  it("renders the empty state when there are no runs", () => {
    setTask(task());
    setRuns([]);
    renderPage();
    expect(screen.getByTestId("task-detail-runs-empty")).toHaveTextContent("No runs yet.");
  });

  it("labels an automatic retry with its attempt", () => {
    setTask(task());
    setRuns([
      run({ id: "run_2", retryAttempt: 2, scheduledAt: 1_700_000_600 }),
      run({ id: "run_1", status: "failed", errorCode: "host_offline" }),
    ]);
    renderPage();
    const [retry, firstTry] = screen.getAllByTestId("task-detail-run");
    expect(within(retry).getByTestId("run-retry-attempt")).toHaveTextContent("Retry 2");
    expect(within(firstTry).queryByTestId("run-retry-attempt")).toBeNull();
  });

  it("renders a READ succeeded run with a grey dot ('Completed' tooltip) and a clickable row", async () => {
    // No read state for the conversation, and no server unread flag.
    setTask(task());
    setRuns([run({ status: "succeeded", conversationId: "c_9" })]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    expect(row).toHaveAttribute("data-run-status", "succeeded");
    expect(within(row).getByTestId("run-duration")).toHaveTextContent("1m 42s");
    // A success has nothing to explain below the timestamp.
    expect(within(row).queryByTestId("run-failure")).toBeNull();
    // Read success → a muted grey dot (left column), not the blue unread one.
    await waitFor(() => expect(row).toHaveAttribute("data-run-unread", "false"));
    const dot = within(row).getByTestId("run-status-dot");
    expect(dot).toHaveAttribute("data-run-icon", "read");
    expect(dot.className).toContain("bg-muted-foreground/40");
    // The whole row is the anchor to /c/:conversationId, and it names the status
    // for assistive technology, which can't see the dot.
    const link = within(row).getByTestId("run-open");
    expect(link.tagName).toBe("A");
    expect(link).toHaveAttribute("href", "/c/c_9");
    expect(link.className).toContain("cursor-pointer");
    expect(link).toHaveAccessibleName(/^Completed/);
  });

  it("renders an unread dot (brand-accent) with an 'Unread' tooltip for an unread success", async () => {
    markConversationUnread("c_9", 1_700_000_500);
    setTask(task());
    setRuns([run({ status: "succeeded", conversationId: "c_9" })]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    // The dot flips to the unread state once the unread query resolves.
    await waitFor(() => expect(row).toHaveAttribute("data-run-unread", "true"));
    const dot = within(row).getByTestId("run-status-dot");
    expect(dot).toHaveAttribute("data-run-icon", "unread");
    // Color matches the sidebar's unread indicator (brand-accent, not blue-500).
    expect(dot.className).toContain("bg-brand-accent");
    expect(within(row).getByTestId("run-open")).toHaveAccessibleName(/^Unread/);
    // No status ICON (that leading slot only holds fail/skip icons).
    expect(within(row).queryByTestId("run-status-icon")).toBeNull();
    // Focusing the tooltip trigger (Radix opens on focus in jsdom) → "Unread".
    fireEvent.focus(dot);
    await waitFor(() => expect(screen.getAllByText("Unread").length).toBeGreaterThan(0));
  });

  it("shows the server's viewerUnread until the session is opened, then clears without a refetch", async () => {
    // No local read state yet, as on a fresh page load: the server flag drives the dot.
    setTask(task());
    setRuns([
      run({
        status: "succeeded",
        conversationId: "c_server_unread",
        conversationUpdatedAt: 1_700_000_500,
        conversationStatus: "idle",
        viewerUnread: true,
      }),
    ]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    await waitFor(() => expect(row).toHaveAttribute("data-run-unread", "true"));
    const dot = within(row).getByTestId("run-status-dot");
    expect(dot).toHaveAttribute("data-run-icon", "unread");

    // Opening the session writes local read state; the cached run payload still
    // says viewerUnread, but the newer local read wins.
    act(() => {
      seedReadState([]);
      markConversationSeen("c_server_unread", 1_700_000_600);
    });
    await waitFor(() => expect(row).toHaveAttribute("data-run-unread", "false"));
  });

  it("treats a deleted/missing conversation (no payload) as read: grey dot, still clickable", async () => {
    markConversationUnread("c_gone", 1_700_000_500); // would be unread IF it existed
    setTask(task());
    // A run whose conversation was deleted: the backend returns null for the
    // enriched fields (no conversation found in the store).
    setRuns([
      run({
        status: "succeeded",
        conversationId: "c_gone",
        conversationUpdatedAt: null,
        conversationStatus: null,
        viewerUnread: null,
      }),
    ]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    await waitFor(() => expect(row).toHaveAttribute("data-run-unread", "false"));
    const dot = within(row).getByTestId("run-status-dot");
    expect(dot).toHaveAttribute("data-run-icon", "read");
    expect(dot.className).toContain("bg-muted-foreground/40");
    expect(within(row).getByTestId("run-open")).toHaveAttribute("href", "/c/c_gone");
  });

  it("reads a session the sidebar hasn't loaded by its server last-seen", async () => {
    // Read on another device at 400, updated at 500, never flagged unread, and
    // unknown to this browser: unread, as the session list would show it.
    setTask(task());
    setRuns([
      run({
        id: "run_seen_before",
        conversationId: "c_remote",
        conversationUpdatedAt: 1_700_000_500,
        viewerLastSeen: 1_700_000_400,
        viewerUnread: false,
      }),
    ]);
    renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("task-detail-run")).toHaveAttribute("data-run-unread", "true"),
    );
  });

  it("reads a session seen after its last update as read", () => {
    setTask(task());
    setRuns([
      run({
        conversationId: "c_remote",
        conversationUpdatedAt: 1_700_000_500,
        viewerLastSeen: 1_700_000_500,
        viewerUnread: false,
      }),
    ]);
    renderPage();
    expect(screen.getByTestId("task-detail-run")).toHaveAttribute("data-run-unread", "false");
  });

  it.each([
    ["sandbox_registration_timeout", "Sandbox", "The sandbox didn't connect in time."],
    [
      "permission_harness_unresolved",
      "Permissions",
      "Couldn't load the agent's permission settings. Restore access to the agent and retry.",
    ],
    [
      "permission_mode_unsupported",
      "Permissions",
      "The saved permission isn't supported by this agent. Edit the automation to change or clear it.",
    ],
  ])(
    "renders a failed %s run with its stage and recovery message",
    async (errorCode, stage, reason) => {
      setTask(task());
      setRuns([
        run({
          id: "run_fail",
          status: "failed",
          errorCode,
          conversationId: null,
        }),
      ]);
      renderPage();
      const row = screen.getByTestId("task-detail-run");
      const icon = within(row).getByTestId("run-status-icon");
      expect(icon).toHaveAttribute("data-run-icon", "failed");
      expect(icon.getAttribute("class") ?? "").toContain("text-amber-500");
      expect(within(row).getByTestId("run-failure-stage")).toHaveTextContent(stage);
      expect(within(row).getByTestId("run-failure")).toHaveTextContent(`${stage} · ${reason}`);
      fireEvent.focus(icon);
      await waitFor(() => expect(screen.getAllByText("Failed").length).toBeGreaterThan(0));
    },
  );

  it("names no stage for an unknown error code but still gives a reason", () => {
    setTask(task());
    setRuns([run({ status: "failed", errorCode: "some_new_code", conversationId: null })]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    expect(within(row).queryByTestId("run-failure-stage")).toBeNull();
    expect(within(row).getByTestId("run-failure")).toHaveTextContent("Run failed.");
  });

  it("keeps a failed run that created a session linked to it", () => {
    setTask(task());
    setRuns([run({ status: "failed", errorCode: "runner_start_failed", conversationId: "c_7" })]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    const link = within(row).getByTestId("run-open");
    expect(link).toHaveAttribute("href", "/c/c_7");
    expect(link).toHaveAccessibleName(/Runner · The agent didn't start\./);
    expect(within(row).getByTestId("run-failure")).toHaveTextContent(
      "Runner · The agent didn't start.",
    );
    // A run that recorded no failure detail shows no detail line.
    expect(within(row).queryByTestId("run-failure-detail")).toBeNull();
  });

  it("shows a failed run's detail under its reason", () => {
    setTask(task());
    setRuns([
      run({
        status: "failed",
        errorCode: "sandbox_registration_timeout",
        errorDetail: "the sandbox did not register within 720 seconds — refresh your credentials",
        conversationId: "c_7",
      }),
    ]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    expect(within(row).getByTestId("run-failure")).toHaveTextContent(
      "Sandbox · The sandbox didn't connect in time.",
    );
    expect(within(row).getByTestId("run-failure-detail")).toHaveTextContent(
      "the sandbox did not register within 720 seconds — refresh your credentials",
    );
  });

  it("labels a run that hasn't started yet as Queued", () => {
    setTask(task());
    setRuns([run({ status: "scheduled", firedAt: null, finishedAt: null, conversationId: null })]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    expect(within(row).getByTestId("run-status-label")).toHaveTextContent("Queued");
    expect(within(row).getByTestId("run-status-dot")).toHaveAttribute("data-run-icon", "pending");
  });

  it("shows a starting run with a spinner", async () => {
    setTask(task());
    setRuns([run({ status: "starting", firedAt: null, finishedAt: null, conversationId: null })]);
    renderPage();
    const icon = within(screen.getByTestId("task-detail-run")).getByTestId("run-status-icon");
    expect(icon).toHaveAttribute("data-run-icon", "starting");
    expect(
      within(screen.getByTestId("task-detail-run")).getByTestId("run-status-label"),
    ).toHaveTextContent("Starting");
    fireEvent.focus(icon);
    await waitFor(() => expect(screen.getAllByText("Starting").length).toBeGreaterThan(0));
  });

  it("renders a skipped run with a muted calendar-off icon and is NOT clickable", async () => {
    setTask(task());
    setRuns([
      run({
        id: "run_skip",
        status: "skipped",
        errorCode: "no_online_host",
        firedAt: null,
        finishedAt: null,
        conversationId: null,
      }),
    ]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    const icon = within(row).getByTestId("run-status-icon");
    expect(icon).toHaveAttribute("data-run-icon", "skipped");
    expect(icon.getAttribute("class") ?? "").toContain("text-muted-foreground");
    expect(within(row).getByTestId("run-failure")).toHaveTextContent(
      "Host · None of your hosts was online.",
    );
    fireEvent.focus(icon);
    await waitFor(() => expect(screen.getAllByText("Skipped").length).toBeGreaterThan(0));
    // No conversation → NOT a clickable row (no anchor, no hover/pointer), and
    // no finished timestamps → no duration.
    expect(within(row).queryByTestId("run-open")).toBeNull();
    expect(within(row).queryByTestId("run-duration")).toBeNull();
  });

  it("renders a RUNNING run with a spinning loader icon and a 'Running' tooltip", async () => {
    setTask(task());
    setRuns([
      run({
        id: "run_running",
        status: "running",
        conversationId: null,
        firedAt: 1_700_000_000,
        finishedAt: null,
      }),
    ]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    const icon = within(row).getByTestId("run-status-icon");
    expect(icon).toHaveAttribute("data-run-icon", "running");
    expect(icon.getAttribute("class") ?? "").toContain("animate-spin");
    // It is an svg icon, not the dot span.
    expect(within(row).queryByTestId("run-status-dot")).toBeNull();
    // Tooltip reads "Running".
    fireEvent.focus(icon);
    await waitFor(() => expect(screen.getAllByText("Running").length).toBeGreaterThan(0));
  });

  it("keeps spinning for a SUCCEEDED run whose session is still running", async () => {
    setTask(task());
    setRuns([
      run({ status: "succeeded", conversationId: "conv_live", conversationStatus: "running" }),
    ]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    const icon = within(row).getByTestId("run-status-icon");
    expect(icon).toHaveAttribute("data-run-icon", "session-running");
    expect(icon.getAttribute("class") ?? "").toContain("animate-spin");
    expect(within(row).queryByTestId("run-status-dot")).toBeNull();
    expect(within(row).getByTestId("run-status-label")).toHaveTextContent("Session running");
    fireEvent.focus(icon);
    await waitFor(() =>
      expect(screen.getAllByText("Session still running").length).toBeGreaterThan(0),
    );
  });

  it("shows Completed once the succeeded run's session is idle", () => {
    setTask(task());
    setRuns([
      run({ status: "succeeded", conversationId: "conv_done", conversationStatus: "idle" }),
    ]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    expect(within(row).queryByTestId("run-status-icon")).toBeNull();
    expect(within(row).queryByTestId("run-status-label")).toBeNull();
    expect(within(row).getByTestId("run-status-dot")).toHaveAttribute("data-run-icon", "read");
  });

  it("a RUNNING run with a conversationId renders a clickable link", () => {
    setTask(task());
    setRuns([
      run({
        id: "run_running_linked",
        status: "running",
        conversationId: "c_run",
        firedAt: 1_700_000_000,
        finishedAt: null,
      }),
    ]);
    renderPage();
    const row = screen.getByTestId("task-detail-run");
    const link = within(row).getByTestId("run-open");
    expect(link).toHaveAttribute("href", "/c/c_run");
    expect(link.tagName).toBe("A");
  });

  it("renders an error message when run history fails to load", () => {
    setTask(task());
    setRuns([], { isError: true });
    renderPage();
    expect(screen.getByTestId("task-detail-runs-error")).toBeInTheDocument();
  });
});

describe("auto-mark runs unread", () => {
  it("marks a newly-completed run unread when it transitions running→succeeded", async () => {
    setTask(task());
    // First render: one running run (sets baseline — NOT marked).
    setRuns([
      run({
        id: "run_new",
        status: "running",
        conversationId: "c_new",
        firedAt: 1_700_000_000,
        finishedAt: null,
        conversationUpdatedAt: 1_700_000_100,
        conversationStatus: "running",
      }),
    ]);
    const { rerender } = renderPage();
    expect(seedRunUnreadBaseline).not.toHaveBeenCalled();

    // The run completes a second after its session's last update: completion
    // and the session's updated_at are written separately.
    setRuns([
      run({
        id: "run_new",
        status: "succeeded",
        conversationId: "c_new",
        firedAt: 1_700_000_000,
        finishedAt: 1_700_000_101,
        conversationUpdatedAt: 1_700_000_100,
        conversationStatus: "idle",
      }),
    ]);
    rerender(pageTree());

    expect(seedRunUnreadBaseline).toHaveBeenCalledWith("c_new", 1_700_000_100);
    await waitFor(() =>
      expect(screen.getByTestId("task-detail-run")).toHaveAttribute("data-run-unread", "true"),
    );
  });

  it("keeps a session read when it was read at or after the completed run's last update", async () => {
    setTask(task());
    setRuns([]);
    const { rerender } = renderPage();
    act(() => {
      seedReadState([]);
      markConversationSeen("c_read", 1_700_000_100);
    });

    setRuns([
      run({
        status: "succeeded",
        conversationId: "c_read",
        conversationUpdatedAt: 1_700_000_100,
        conversationStatus: "idle",
      }),
    ]);
    rerender(pageTree());

    await waitFor(() =>
      expect(screen.getByTestId("task-detail-run")).toHaveAttribute("data-run-unread", "false"),
    );
  });

  it("does NOT re-mark a run that was already opened (resurrection guard)", () => {
    setTask(task());
    // First render: empty runs (baseline seeded as empty).
    setRuns([]);
    const { rerender } = renderPage();
    expect(seedRunUnreadBaseline).not.toHaveBeenCalled();

    // Run completes — gets marked once.
    setRuns([run({ id: "run_1", status: "succeeded", conversationId: "c_opened" })]);
    rerender(pageTree());
    expect(seedRunUnreadBaseline).toHaveBeenCalledTimes(1);

    // The user opens the session, then the next poll returns the same runs.
    act(() => {
      seedReadState([]);
      markConversationSeen("c_opened", 1_800_000_000);
    });
    rerender(pageTree());
    // The id is in the ref, so the open isn't undone.
    expect(seedRunUnreadBaseline).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("task-detail-run")).toHaveAttribute("data-run-unread", "false");
  });

  it("does NOT auto-mark pre-existing terminal runs on first page load (no-retroactive guard)", () => {
    setTask(task());
    // First render: two already-succeeded runs (pre-existing history).
    setRuns([
      run({ id: "run_old_1", status: "succeeded", conversationId: "c_old_1" }),
      run({ id: "run_old_2", status: "succeeded", conversationId: "c_old_2" }),
    ]);
    renderPage();
    // Baseline seeds both ids as already-seen → seedRunUnreadBaseline never called.
    expect(seedRunUnreadBaseline).not.toHaveBeenCalled();
  });

  it("does NOT auto-mark a run that finished while the page was closed (stale cache)", () => {
    setTask(task());
    // Returning to the page: the query still holds the run as running from the
    // last visit, and the first fetch after mounting shows it already done.
    setRuns(
      [run({ id: "run_away", status: "running", conversationId: "c_away", finishedAt: null })],
      { cached: true },
    );
    const { rerender } = renderPage();
    setRuns([run({ id: "run_away", status: "succeeded", conversationId: "c_away" })]);
    rerender(pageTree());

    expect(seedRunUnreadBaseline).not.toHaveBeenCalled();
    expect(screen.getByTestId("task-detail-run")).toHaveAttribute("data-run-unread", "false");
  });

  it("does NOT auto-mark another task's history when the route switches tasks in place", () => {
    setTask(task());
    setRuns([run({ id: "run_a", status: "succeeded", conversationId: "c_a" })]);
    const { rerender } = renderPage();

    // Browser history jumps straight to task B, keeping this route mounted: its
    // cached history first, then its first fetched response.
    routeParams = { taskId: "st_2" };
    setTask(task({ id: "st_2" }));
    setRuns([run({ id: "run_b", status: "succeeded", conversationId: "c_b" })], { cached: true });
    rerender(pageTree());
    setRuns([run({ id: "run_b", status: "succeeded", conversationId: "c_b" })]);
    rerender(pageTree());

    expect(seedRunUnreadBaseline).not.toHaveBeenCalled();
  });
});

it("names an event trigger's events in place of its server-kept rule and next run", () => {
  setTask(
    task({
      rrule: "FREQ=WEEKLY",
      sessionMode: "continue",
      nextRunAt: "2026-03-10T14:00:00Z",
      triggerConfig: { provider: "omnigent", events: ["turn.completed", "turn.failed"] },
    }),
  );
  render(
    <CapabilitiesProvider
      info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { automations_v2: true } }}
    >
      {pageTree()}
    </CapabilitiesProvider>,
  );
  const schedule = screen.getByTestId("task-detail-schedule");
  expect(schedule).toHaveTextContent("Runs on Turn completed, Turn failed");
  expect(schedule).not.toHaveTextContent("Next run");
  expect(schedule).not.toHaveTextContent("Weekly");
});

it.each(["continue", "new"] as const)(
  "keeps manual controls for new-session template prompts: %s",
  (sessionMode) => {
    setTask(
      task({
        prompt: "This automation watches Jira and starts one Omnigent session",
        rrule: "FREQ=MINUTELY;INTERVAL=10",
        sessionMode,
        nextRunAt: "2026-03-10T14:00:00Z",
      }),
    );
    render(
      <CapabilitiesProvider
        info={{
          ...SERVER_INFO_OFFLINE_FALLBACK,
          features: { automations_v2: true },
        }}
      >
        {pageTree()}
      </CapabilitiesProvider>,
    );
    const schedule = screen.getByTestId("task-detail-schedule");
    if (sessionMode === "continue") {
      expect(schedule).toHaveTextContent("Runs when new items match");
      expect(schedule).not.toHaveTextContent("Every 10 minutes");
      expect(schedule).not.toHaveTextContent("Next run");
      expect(screen.queryByTestId("task-detail-run-now")).not.toBeInTheDocument();
    } else {
      expect(schedule).toHaveTextContent("Every 10 minutes");
      expect(schedule).toHaveTextContent("Next run");
      expect(screen.getByTestId("task-detail-run-now")).toBeInTheDocument();
    }
  },
);

describe("runs of a saved workflow", () => {
  const WORKFLOW_PROMPT = `/workflow Run the saved workflow "Triage" (ID ${"9".repeat(32)}).`;
  const STEPS: ScheduledTaskRunSteps = {
    runId: "run_1",
    planId: "plan_1",
    planGraphRevision: "graph-0",
    isCurrent: true,
    workflowId: "9".repeat(32),
    planName: "Triage",
    steps: [
      { id: "explore", name: "Explore", goal: null, depends_on: [] },
      { id: "fix", name: "Fix", goal: null, depends_on: ["explore"] },
    ],
    statuses: [
      {
        id: "s1",
        position: 1,
        created_at: 1_700_000_100,
        scheduled_task_run_id: "run_1",
        step: "explore",
        author: { type: "agent" },
        kind: "status",
        content: { status: "done", text: "Found it", graph_revision: "graph-0" },
      },
    ],
  };

  beforeEach(() => {
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(new Map());
  });

  // Runs show their plans only while the server offers workflows.
  const pageWithWorkflows = () => (
    <CapabilitiesProvider info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { workflows: true } }}>
      {pageTree()}
    </CapabilitiesProvider>
  );
  const renderWithWorkflows = () => render(pageWithWorkflows());

  it("keeps a stale no-work result from skipping a revised run's steps", () => {
    setTask(task({ prompt: WORKFLOW_PROMPT }));
    setRuns([run({ id: "run_1", status: "succeeded", conversationId: "c_9" })]);
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(
      new Map([
        [
          "run_1",
          {
            ...STEPS,
            planGraphRevision: "graph-1",
            statuses: [
              {
                ...STEPS.statuses[0]!,
                content: {
                  status: "no_work",
                  text: "No eligible records",
                  graph_revision: "graph-0",
                },
              },
            ],
          },
        ],
      ]),
    );
    renderWithWorkflows();
    const segments = screen.getAllByTestId("tasks-progress-segment");
    expect(segments.map((segment) => segment.getAttribute("aria-label"))).toEqual([
      "Task 1, Explore: No work",
      "Task 2, Fix: Not started",
    ]);
  });

  it.each([false, true])("shows each run's tasks and graph (trigger header=%s)", (header) => {
    const prompt = header
      ? encodeTriggerPrompt(
          {
            ...emptyTriggerFields("github"),
            source: "github",
            scope: "example/project",
            instructions: WORKFLOW_PROMPT,
            worker: {
              placement: "same_host",
              agentId: null,
              model: "",
              effort: "",
              permissionMode: "",
            },
          },
          { sessionLink: "https://example.test/c/CONVERSATION_ID" },
        )
      : WORKFLOW_PROMPT;
    setTask(task({ prompt }));
    const completedRun = run({ id: "run_1", status: "succeeded", conversationId: "c_9" });
    setRuns([completedRun]);
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(new Map([["run_1", STEPS]]));
    const renderWorkflowPage = () => (
      <CapabilitiesProvider
        info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { workflows: true } }}
      >
        {pageTree()}
      </CapabilitiesProvider>
    );
    const { rerender } = render(renderWorkflowPage());

    expect(screen.getByRole("heading", { name: "Runs" })).toBeInTheDocument();
    expect(hooks.useScheduledTaskRunSteps).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      true,
    );
    const row = screen.getByTestId("task-detail-run");
    // The row still opens its session.
    expect(within(row).getByTestId("run-open")).toHaveAttribute("href", "/c/c_9");
    const segments = within(row).getAllByTestId("tasks-progress-segment");
    expect(segments.map((segment) => segment.getAttribute("aria-label"))).toEqual([
      "Task 1, Explore: Done",
      "Task 2, Fix: Ready",
    ]);
    // Its session went idle with Fix still to do, so the row can continue the plan.
    expect(within(row).getByRole("button", { name: "Continue the plan" })).toBeInTheDocument();

    fireEvent.click(within(row).getByTestId("run-graph-button"));
    const overlay = screen.getByTestId("workflow-graph-overlay");
    expect(overlay).toHaveAttribute("data-title", "Triage");
    expect(overlay).toHaveTextContent("explore:done fix:ready");
    fireEvent.click(within(overlay).getByRole("button", { name: "Close graph" }));
    expect(screen.queryByTestId("workflow-graph-overlay")).toBeNull();

    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(
      new Map([
        [
          "run_1",
          {
            ...STEPS,
            statuses: [
              ...STEPS.statuses,
              {
                ...STEPS.statuses[0]!,
                id: "s2",
                position: 2,
                step: "fix",
                content: { status: "started", text: "Working" },
              },
            ],
          },
        ],
      ]),
    );
    for (const activity of [{ background_work_running: true }, { status: "running" as const }]) {
      setRuns([completedRun]);
      vi.mocked(useOptionalLoadedConversations).mockReturnValue({
        ...conversationPage([conversation("c_9", activity)]).data!,
        pageParams: [undefined],
      });
      rerender(renderWorkflowPage());
      expect(within(row).getByRole("button", { name: "Stop" })).toBeInTheDocument();
      expect(within(row).getAllByTestId("tasks-progress-segment")[1]).toHaveAttribute(
        "aria-label",
        "Task 2, Fix: Running",
      );
      fireEvent.click(within(row).getByTestId("run-graph-button"));
      expect(screen.getByTestId("workflow-graph-overlay")).toHaveTextContent("fix:running");

      // The sidebar settles before the next run-list refresh.
      setRuns([{ ...completedRun, conversationStatus: "running" }]);
      vi.mocked(useOptionalLoadedConversations).mockReturnValue({
        ...conversationPage([conversation("c_9")]).data!,
        pageParams: [undefined],
      });
      rerender(renderWorkflowPage());
      expect(within(row).getByRole("button", { name: "Continue the plan" })).toBeInTheDocument();
      expect(screen.getByTestId("workflow-graph-overlay")).toHaveTextContent("fix:stopped");
      fireEvent.click(screen.getByRole("button", { name: "Close graph" }));
    }

    // A final result can finish the workflow without filling in every earlier status.
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(
      new Map([["run_1", { ...STEPS, statuses: [{ ...STEPS.statuses[0]!, step: "fix" }] }]]),
    );
    rerender(renderWorkflowPage());
    expect(within(row).queryByTestId("plan-continue")).toBeNull();
    expect(within(row).queryByTestId("plan-stop")).toBeNull();

    vi.mocked(useOptionalLoadedConversations).mockReturnValue({
      ...conversationPage([conversation("c_9", { background_work_running: true })]).data!,
      pageParams: [undefined],
    });
    rerender(renderWorkflowPage());
    expect(within(row).queryByTestId("plan-continue")).toBeNull();
    expect(within(row).queryByTestId("plan-stop")).toBeNull();

    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(
      new Map([
        [
          "run_1",
          {
            ...STEPS,
            planGraphRevision: undefined,
            statuses: [STEPS.statuses[0]!, { ...STEPS.statuses[0]!, id: "s2", step: "fix" }],
          },
        ],
      ]),
    );
    rerender(renderWorkflowPage());
    expect(within(row).getByRole("button", { name: "Stop" })).toBeInTheDocument();
  });

  it("shows Stopping… on a run's row from Stop until its session stops, then Continue", async () => {
    setTask(task({ prompt: WORKFLOW_PROMPT }));
    const runningRun = run({
      id: "run_1",
      status: "succeeded",
      conversationId: "c_9",
      conversationStatus: "running",
    });
    setRuns([runningRun]);
    const fixStarted = {
      ...STEPS.statuses[0]!,
      id: "s2",
      position: 2,
      step: "fix",
      content: { status: "started", text: "Working" },
    };
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(
      new Map([["run_1", { ...STEPS, statuses: [...STEPS.statuses, fixStarted] }]]),
    );
    const fetchMessage = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () =>
        new Response(JSON.stringify({ queued: true }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
    );
    onTestFinished(() => {
      fetchMessage.mockRestore();
      usePlanStops.setState({ requests: {}, settledStops: {} });
    });
    const { rerender } = renderWithWorkflows();
    const row = screen.getByTestId("task-detail-run");
    fireEvent.click(within(row).getByRole("button", { name: "Stop" }));
    expect(within(row).getByTestId("plan-stopping")).toBeDisabled();
    await waitFor(() => expect(usePlanStops.getState().requests.c_9).toMatchObject({ sent: true }));
    expect(fetchMessage).toHaveBeenCalledWith(
      "/v1/sessions/c_9/events",
      expect.objectContaining({ method: "POST" }),
    );
    expect(within(row).getByTestId("plan-stopping")).toBeInTheDocument();

    setRuns([{ ...runningRun, conversationStatus: "idle" }]);
    rerender(pageWithWorkflows());
    expect(within(row).queryByTestId("plan-stopping")).toBeNull();
    expect(within(row).getByRole("button", { name: "Continue the plan" })).toBeInTheDocument();
  });

  it.each([false, true])(
    "keeps earlier continuations read-only (completed=%s)",
    async (completed) => {
      setTask(task({ prompt: WORKFLOW_PROMPT }));
      setRuns([
        run({
          id: "run_1",
          status: "succeeded",
          conversationId: "c_9",
          conversationStatus: "running",
        }),
        run({
          id: "run_2",
          status: "running",
          conversationId: "c_9",
          conversationStatus: "running",
        }),
      ]);
      const historical = {
        ...STEPS,
        isCurrent: false,
        statuses: completed
          ? [...STEPS.statuses, { ...STEPS.statuses[0]!, id: "s2", step: "fix" }]
          : [{ ...STEPS.statuses[0]!, content: { status: "started", text: "Working" } }],
      };
      vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(
        new Map([
          ["run_1", historical],
          ["run_2", { ...STEPS, runId: "run_2" }],
        ]),
      );
      vi.mocked(useOptionalLoadedConversations).mockReturnValue({
        ...conversationPage([conversation("c_9", { background_work_running: true })]).data!,
        pageParams: [undefined],
      });
      render(
        <CapabilitiesProvider
          info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { workflows: true } }}
        >
          {pageTree()}
        </CapabilitiesProvider>,
      );
      const [old, current] = screen.getAllByTestId("task-detail-run");
      expect(within(old!).queryByTestId("plan-stop")).toBeNull();
      expect(within(old!).queryByTestId("plan-continue")).toBeNull();
      expect(within(old!).queryByTestId("run-status-label")).toBeNull();
      expect(within(current!).getByRole("button", { name: "Stop" })).toBeInTheDocument();
      // Both runs share the session, and each row keeps its own run's words.
      expect(within(old!).getByTestId("run-status-text")).toHaveTextContent(
        completed ? "Done: Found it" : "Started: Working",
      );
      expect(within(current!).getByTestId("run-status-text")).toHaveTextContent("Done: Found it");
      fireEvent.focus(within(old!).getAllByTestId("tasks-progress-segment")[0]!);
      expect(await screen.findByTestId("tasks-progress-card")).toHaveTextContent("Explore");
      expect(screen.queryByTestId("tasks-progress-menu")).toBeNull();
      fireEvent.click(within(old!).getByTestId("run-graph-button"));
      expect(screen.getByTestId("workflow-graph-overlay")).toHaveTextContent(
        `explore:${completed ? "done" : "stopped"}`,
      );
    },
  );

  it("says what each run's agent last wrote about its work", () => {
    setTask(task({ prompt: WORKFLOW_PROMPT }));
    setRuns([
      run({ id: "run_1", status: "succeeded", conversationId: "c_9" }),
      run({ id: "run_2", status: "succeeded", conversationId: "c_8" }),
      run({ id: "run_3", status: "succeeded", conversationId: "c_7" }),
      run({ id: "run_4", status: "succeeded", conversationId: "c_6" }),
    ]);
    const written = (position: number, step: string, status: string, text: string | null) => ({
      ...STEPS.statuses[0]!,
      id: `s${position}`,
      position,
      step,
      content: { status, text },
    });
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(
      new Map([
        ["run_1", STEPS],
        [
          "run_2",
          {
            ...STEPS,
            runId: "run_2",
            statuses: [
              written(1, "explore", "done", "Found it"),
              written(2, "fix", "failed", "CI is down"),
            ],
          },
        ],
        [
          "run_3",
          {
            ...STEPS,
            runId: "run_3",
            // An earlier invocation of a continued session keeps its own words.
            isCurrent: false,
            statuses: [
              written(1, "explore", "done", "Found it"),
              written(2, "fix", "needs_input", "Approve the deploy?"),
              written(3, "ship", "started", null),
            ],
          },
        ],
        [
          "run_4",
          {
            ...STEPS,
            runId: "run_4",
            statuses: [
              written(1, "explore", "done", "Found it"),
              written(2, "fix", "started", "Retrying the build"),
            ],
          },
        ],
      ]),
    );
    renderWithWorkflows();

    const [first, second, third, fourth] = screen
      .getAllByTestId("task-detail-run")
      .map((row) => within(row).getByTestId("run-status-text"));
    expect(first).toHaveTextContent("Done: Found it");
    expect(first!.className).not.toContain("text-amber");
    // A failed step stands out, and what happened is shown before the words.
    expect(second).toHaveTextContent("Failed: CI is down");
    expect(within(second!).getByText("Failed:")).not.toHaveClass("sr-only");
    expect(second).toHaveAttribute("data-run-status", "failed");
    expect(second!.className).toContain("text-amber-700");
    expect(second).toHaveAttribute("title", "CI is down");
    // A started step has no words, so the newest ones are shown.
    expect(third).toHaveTextContent("Waiting for you: Approve the deploy?");
    // A started step that has words shows them, after its own prefix.
    expect(fourth).toHaveTextContent("Started: Retrying the build");
    expect(fourth).toHaveAttribute("data-run-status", "started");
  });

  it("shows no status text for a run without a plan, or whose agent gave no words", () => {
    setTask(task({ prompt: WORKFLOW_PROMPT }));
    setRuns([
      run({ id: "run_1", status: "succeeded", conversationId: "c_9" }),
      run({ id: "run_2", status: "succeeded", conversationId: "c_8" }),
    ]);
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(
      new Map([
        [
          "run_2",
          {
            ...STEPS,
            runId: "run_2",
            statuses: [{ ...STEPS.statuses[0]!, content: { status: "started", text: null } }],
          },
        ],
      ]),
    );
    renderWithWorkflows();
    expect(screen.queryByTestId("run-status-text")).toBeNull();
  });

  it("opens the run's workflow left of the graph button, with the Workflows page on", () => {
    setTask(task({ prompt: WORKFLOW_PROMPT }));
    setRuns([run({ id: "run_1", status: "succeeded", conversationId: "c_9" })]);
    const renderRun = (steps: ScheduledTaskRunSteps, workflowsPage: boolean) => {
      vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(new Map([["run_1", steps]]));
      return render(
        <CapabilitiesProvider
          info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { workflows: workflowsPage } }}
        >
          {pageTree()}
        </CapabilitiesProvider>,
      );
    };

    renderRun(STEPS, true);
    const row = screen.getByTestId("task-detail-run");
    const link = within(row).getByRole("link", { name: "Open workflow “Triage”" });
    expect(link).toHaveAttribute("href", `/workflows/${"9".repeat(32)}`);
    expect(link.nextElementSibling).toBe(within(row).getByTestId("run-graph-button"));
    cleanup();

    // Not without the Workflows page, nor for a run whose plan names no workflow.
    renderRun(STEPS, false);
    expect(screen.queryByTestId("run-graph-button")).toBeNull();
    expect(screen.queryByTestId("run-workflow-button")).toBeNull();
    expect(screen.queryByTestId("tasks-progress-segment")).toBeNull();
    expect(hooks.useScheduledTaskRunSteps).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      false,
    );
    cleanup();
    renderRun({ ...STEPS, workflowId: null }, true);
    expect(screen.getByTestId("run-graph-button")).toBeInTheDocument();
    expect(screen.queryByTestId("run-workflow-button")).toBeNull();
  });

  it("asks for no plans when the server disables workflows", () => {
    setTask(task());
    setRuns([run({ id: "run_1", status: "succeeded", conversationId: "c_9" })]);
    renderPage();

    expect(hooks.useScheduledTaskRunSteps).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      false,
    );
    expect(screen.queryByTestId("tasks-progress-segment")).toBeNull();
    expect(screen.queryByTestId("run-graph-button")).toBeNull();
  });

  it.each([
    "Summarize the new issues.",
    `/workflow Run the saved workflow "Weekly report" (ID ${"8".repeat(32)}).`,
  ])("keeps recorded workflow history after editing the prompt to %s", (prompt) => {
    setTask(task({ prompt }));
    setRuns([run({ id: "run_1", status: "succeeded", conversationId: "c_9" })]);
    vi.mocked(hooks.useScheduledTaskRunSteps).mockReturnValue(new Map([["run_1", STEPS]]));
    render(
      <CapabilitiesProvider
        info={{ ...SERVER_INFO_OFFLINE_FALLBACK, features: { workflows: true } }}
      >
        {pageTree()}
      </CapabilitiesProvider>,
    );

    expect(hooks.useScheduledTaskRunSteps).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      true,
    );
    const row = screen.getByTestId("task-detail-run");
    expect(within(row).getAllByTestId("tasks-progress-segment")).toHaveLength(2);
    expect(within(row).getByRole("link", { name: "Open workflow “Triage”" })).toHaveAttribute(
      "href",
      `/workflows/${"9".repeat(32)}`,
    );
    fireEvent.click(within(row).getByTestId("run-graph-button"));
    expect(screen.getByTestId("workflow-graph-overlay")).toHaveAttribute("data-title", "Triage");
  });
});

describe("run pull requests", () => {
  // `useNow` is mocked to this instant.
  const NOW_S = Date.parse("2026-07-27T12:00:00Z") / 1000;
  const pr = (number: number, overrides: Partial<ScheduledTaskRunPullRequest> = {}) =>
    ({
      url: `https://github.com/example/repo/pull/${number}`,
      provider: "github",
      repository: "example/repo",
      number,
      title: `Change ${number}`,
      relationship: "worked_on",
      state: "OPEN",
      is_draft: false,
      state_checked_at: NOW_S - 60,
      ...overrides,
    }) satisfies ScheduledTaskRunPullRequest;

  const renderWithRunPullRequests = (enabled = true) =>
    render(
      <CapabilitiesProvider
        info={{ ...SERVER_INFO_OFFLINE_FALLBACK, scheduled_task_run_pull_requests: enabled }}
      >
        {pageTree()}
      </CapabilitiesProvider>,
    );

  beforeEach(() => {
    vi.mocked(hooks.useScheduledTaskRunPullRequests).mockReturnValue(
      new Map([
        [
          "run_1",
          {
            runId: "run_1",
            pullRequests: [
              pr(1, { relationship: "created", state: "MERGED" }),
              pr(2, { state: "CLOSED" }),
              pr(3, { is_draft: true }),
            ],
          },
        ],
        [
          "run_2",
          {
            runId: "run_2",
            pullRequests: [pr(4, { state_checked_at: NOW_S - 7200 }), pr(5, { state: null })],
          },
        ],
      ]),
    );
  });

  it("sums up each run's PRs on its first line and lists them when clicked", () => {
    setTask(task());
    setRuns([
      run({ id: "run_1", conversationId: "conv_1" }),
      run({ id: "run_2", conversationId: "conv_2" }),
      run({ id: "run_3", conversationId: "conv_3" }),
    ]);
    renderWithRunPullRequests();

    expect(hooks.useScheduledTaskRunPullRequests).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      true,
    );
    const [first, second, third] = screen.getAllByTestId("task-detail-run");
    const summary = within(first!).getByTestId("run-pull-requests");
    expect(summary).toHaveTextContent("PRs: 1 draft, 1 merged, 1 closed");
    expect(summary.tagName).toBe("BUTTON");
    // A control of its own, so it sits outside the row's link to its session.
    expect(within(first!).getByTestId("run-open")).not.toContainElement(summary);
    expect(within(second!).getByTestId("run-pull-requests")).toHaveTextContent(
      "PRs: 1 open, 1 unknown",
    );
    expect(within(third!).queryByTestId("run-pull-requests")).toBeNull();

    fireEvent.click(summary);
    const list = screen.getByTestId("run-pull-request-list");
    const rows = within(list).getAllByTestId("run-pull-request");
    expect(rows.map((row) => row.dataset.prStatus)).toEqual(["merged", "closed", "draft"]);
    const [merged, closed] = rows;
    expect(merged).toHaveAttribute("data-pr-relationship", "created");
    const link = within(merged!).getByRole("link");
    expect(link).toHaveAttribute("href", "https://github.com/example/repo/pull/1");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAccessibleName(
      "example/repo #1 · Merged · Change 1 · Opened by this run (opens in a new tab)",
    );
    expect(closed).toHaveTextContent("Closed without merging");

    fireEvent.click(within(second!).getByTestId("run-pull-requests"));
    const [stale] = within(screen.getByTestId("run-pull-request-list")).getAllByTestId(
      "run-pull-request",
    );
    expect(stale).toHaveTextContent("Open · as of 2h ago");
  });

  it("asks for no PRs from a server without the route, or for a viewer", () => {
    setRuns([run({ id: "run_1", conversationId: "conv_1" })]);
    setTask(task());
    const { unmount } = renderWithRunPullRequests(false);
    expect(hooks.useScheduledTaskRunPullRequests).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      false,
    );
    expect(screen.queryByTestId("run-pull-requests")).toBeNull();
    unmount();

    setTask(task({ viewerRole: "viewer" }));
    renderWithRunPullRequests();
    expect(hooks.useScheduledTaskRunPullRequests).toHaveBeenLastCalledWith(
      "st_1",
      expect.any(Array),
      false,
    );
    expect(screen.queryByTestId("run-pull-requests")).toBeNull();
  });
});

describe("run history chart", () => {
  const renderWithChart = (enabled = true) =>
    render(
      <CapabilitiesProvider
        info={{
          ...SERVER_INFO_OFFLINE_FALLBACK,
          features: { automation_run_history_chart: enabled },
        }}
      >
        {pageTree()}
      </CapabilitiesProvider>,
    );

  beforeEach(() => {
    vi.mocked(hooks.useScheduledTaskRunStats).mockReturnValue({
      data: {
        timezone: "UTC",
        days: [
          { date: "2026-11-03", succeeded: 2, failed: 0, skipped: 1, inProgress: 0 },
          { date: "2026-11-04", succeeded: 1, failed: 1, skipped: 0, inProgress: 0 },
        ],
        truncated: false,
      },
      isError: false,
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof hooks.useScheduledTaskRunStats>);
  });

  it("charts the runs above the run list, for the range the viewer picks", () => {
    setTask(task());
    setRuns([run()]);
    renderWithChart();

    expect(screen.getByTestId("run-history-summary")).toHaveTextContent(
      "5 runs · 75% success rate",
    );
    const chart = screen.getByTestId("run-history-chart");
    expect(
      chart.compareDocumentPosition(screen.getByTestId("task-detail-runs")) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(hooks.useScheduledTaskRunStats).toHaveBeenLastCalledWith(
      "st_1",
      28,
      [expect.objectContaining({ id: "run_1" })],
      true,
    );

    fireEvent.click(screen.getByTestId("run-history-range"));
    fireEvent.click(screen.getByRole("option", { name: "Last 7 days" }));
    expect(hooks.useScheduledTaskRunStats).toHaveBeenLastCalledWith(
      "st_1",
      7,
      expect.anything(),
      true,
    );
  });

  it("shows the chart to someone the automation is shared with", () => {
    setTask(task({ viewerRole: "viewer", ownerDisplayName: "Alice" }));
    setRuns([run()]);
    renderWithChart();

    expect(screen.getByTestId("run-history-chart")).toBeInTheDocument();
  });

  it("leaves the chart out where the server doesn't enable it", () => {
    setTask(task());
    setRuns([run()]);
    renderWithChart(false);

    expect(screen.queryByTestId("run-history-chart")).not.toBeInTheDocument();
    expect(hooks.useScheduledTaskRunStats).toHaveBeenLastCalledWith(
      "st_1",
      28,
      expect.anything(),
      false,
    );
  });

  it.each([404, 501])(
    "shows the run list alone when the server answers the counts with %i",
    (status) => {
      // The previous counts are still held when a later request finds no route.
      vi.mocked(hooks.useScheduledTaskRunStats).mockReturnValue({
        data: { timezone: "UTC", days: [], truncated: false },
        isError: true,
        error: new ScheduledTaskApiError("unsupported", status, null),
        isPlaceholderData: false,
      } as unknown as ReturnType<typeof hooks.useScheduledTaskRunStats>);
      setTask(task());
      setRuns([run()]);
      renderWithChart();

      expect(screen.queryByTestId("run-history-chart")).not.toBeInTheDocument();
      expect(
        within(screen.getByTestId("task-detail-runs")).getAllByTestId("task-detail-run"),
      ).toHaveLength(1);
    },
  );

  it("says the counts couldn't load when the server fails", () => {
    vi.mocked(hooks.useScheduledTaskRunStats).mockReturnValue({
      data: undefined,
      isError: true,
      error: new ScheduledTaskApiError("boom", 500, null),
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof hooks.useScheduledTaskRunStats>);
    setTask(task());
    setRuns([run()]);
    renderWithChart();

    expect(screen.getByTestId("run-history-summary")).toHaveTextContent(
      "Couldn’t load the run chart.",
    );
    expect(screen.getAllByTestId("task-detail-run")).toHaveLength(1);
  });

  it("leaves the chart out for an automation that has never run", () => {
    setTask(task());
    setRuns([]);
    renderWithChart();

    expect(screen.getByTestId("task-detail-runs-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("run-history-chart")).not.toBeInTheDocument();
    expect(hooks.useScheduledTaskRunStats).toHaveBeenLastCalledWith("st_1", 28, [], false);
  });
});

describe("Factory watcher detail controls", () => {
  it.each([
    ["task-detail-edit", 2],
    ["task-detail-delete", 3],
    ["task-detail-pause-toggle", 4],
  ] as const)(
    "hands focus to %s when the binding resolves as unbound",
    async (control, tabSteps) => {
      const user = userEvent.setup();
      let resolveBinding!: (response: Response) => void;
      const bindingResponse = new Promise<Response>((resolve) => {
        resolveBinding = resolve;
      });
      const fetchBinding = vi.spyOn(globalThis, "fetch").mockReturnValue(bindingResponse);
      onTestFinished(() => fetchBinding.mockRestore());
      setTask(task({ prompt: factorySlackManager.prompt }));
      render(
        <CapabilitiesProvider
          info={{
            ...SERVER_INFO_OFFLINE_FALLBACK,
            features: { factory: true, automations_v2: true },
          }}
        >
          {pageTree()}
        </CapabilitiesProvider>,
      );
      const restricted = screen.getByTestId(control);
      expect(restricted).toBeDisabled();
      await user.keyboard("{Tab}".repeat(tabSteps));
      expect(restricted.parentElement).toHaveFocus();
      await act(async () => {
        resolveBinding(new Response(JSON.stringify({ data: [], next_cursor: null })));
      });
      await waitFor(() => expect(screen.getByTestId(control)).toBeEnabled());
      expect(screen.getByTestId(control)).toHaveFocus();
      await user.keyboard("{Enter}");
      if (control === "task-detail-edit")
        expect(screen.getByTestId("edit-dialog-open")).toBeInTheDocument();
      else if (control === "task-detail-delete")
        expect(deleteMutate).toHaveBeenCalledWith("st_1", expect.anything());
      else
        expect(updateMutate).toHaveBeenCalledWith(
          { id: "st_1", input: { state: "paused" } },
          expect.anything(),
        );
    },
  );

  it.each(
    (
      [
        ["active", "task-detail-edit", 2, ["hover", "focus", "click"]],
        ["active", "task-detail-delete", 3, ["focus"]],
        ["active", "task-detail-pause-toggle", 5, ["focus"]],
        ["paused", "task-detail-pause-toggle", 5, ["hover", "focus", "click"]],
      ] as const
    ).flatMap(([state, control, tabSteps, interactions]) =>
      interactions.map((interaction) => ({
        state,
        control,
        interaction,
        tabSteps,
      })),
    ),
  )(
    "explains $control by $interaction when $state without mutating",
    async ({ state, control, interaction, tabSteps }) => {
      const user = userEvent.setup({ skipHover: true });
      setTask(task({ prompt: factorySlackManager.prompt, state }));
      render(
        <CapabilitiesProvider
          info={{
            ...SERVER_INFO_OFFLINE_FALLBACK,
            features: { factory: true, automations_v2: true },
          }}
        >
          {pageTree(undefined, true)}
        </CapabilitiesProvider>,
      );
      const item = screen.getByTestId(control);
      if (state === "paused") expect(item).toHaveAccessibleName("Resume automation");
      const wrapper = item.parentElement!;
      if (interaction === "hover") await user.hover(wrapper);
      else if (interaction === "click") await user.click(wrapper);
      else {
        await user.keyboard("{Tab}".repeat(tabSteps));
        expect(wrapper).toHaveFocus();
        expect(screen.getByRole("tooltip")).toBeVisible();
        await user.keyboard("{Enter} ");
      }
      expect(await screen.findByRole("tooltip", {}, { timeout: 2000 })).toHaveTextContent(
        "This automation is managed by the project's Slack link. Go to the project's Connections → Manage channel links to Pause, Resume, Repair or Unlink it. Unlink removes the watcher.",
      );
      expect(item).toBeDisabled();
      fireEvent.click(item);
      expect(updateMutate).not.toHaveBeenCalled();
      expect(deleteMutate).not.toHaveBeenCalled();
      expect(screen.queryByTestId("edit-dialog-open")).toBeNull();
      if (interaction === "focus") {
        cleanup();
        setTask(task({ state }));
        render(
          <CapabilitiesProvider
            info={{
              ...SERVER_INFO_OFFLINE_FALLBACK,
              features: { factory: true, automations_v2: true },
            }}
          >
            {pageTree()}
          </CapabilitiesProvider>,
        );
        const enabled = screen.getByTestId(control);
        await user.keyboard("{Tab}".repeat(tabSteps));
        expect(enabled).toHaveFocus();
        expect(enabled).toBeEnabled();
        await user.hover(enabled);
        expect(screen.queryByRole("tooltip")).toBeNull();
        fireEvent.click(enabled);
        if (control === "task-detail-edit")
          expect(screen.getByTestId("edit-dialog-open")).toBeInTheDocument();
        else
          expect(control === "task-detail-delete" ? deleteMutate : updateMutate).toHaveBeenCalled();
      }
    },
  );
});
