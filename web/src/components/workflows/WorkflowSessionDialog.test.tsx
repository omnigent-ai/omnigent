import { ApiError } from "@/lib/apiError";
import * as identity from "@/lib/identity";
import type * as ProjectsApi from "@/lib/projectsApi";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useProjects } from "@/hooks/useConversations";
import type * as ConversationsModule from "@/hooks/useConversations";
import { type HostDirectoryListing, useHostFilesystem } from "@/hooks/useHostFilesystem";
import { type Host, useHostModelOptions, useHosts } from "@/hooks/useHosts";
import type * as HostsModule from "@/hooks/useHosts";
import { useSandboxModelOptions } from "@/hooks/useSandboxModelOptions";
import type * as SandboxModelOptionsModule from "@/hooks/useSandboxModelOptions";
import type { WorkflowDetail } from "@/hooks/useWorkflow";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { nativeWrapperLabelsForAgent } from "@/lib/nativeCodingAgents";
import type * as RoutingModule from "@/lib/routing";
import { createSession } from "@/lib/sessionsApi";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import {
  REVIEW_PLAN_FIRST,
  createWorkflowPrompt,
  editWorkflowPlanPrompt,
  runSavedWorkflowPrompt,
} from "@/lib/workflow";
import { consumePendingInitialPrompt } from "@/store/chatStore";
import { testAgent } from "@/test/agentFixtures";

import {
  type WorkflowSessionRequest,
  WorkflowSessionDialog,
  WorkflowSessionForm,
} from "./WorkflowSessionDialog";

vi.mock("@/hooks/useHosts", async (original) => ({
  isHostModelCheckPending: (await original<typeof HostsModule>()).isHostModelCheckPending,
  useHosts: vi.fn(),
  useHostModelOptions: vi.fn(),
}));
vi.mock("@/hooks/useAvailableAgents", () => ({ useAvailableAgents: vi.fn() }));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  useProjects: vi.fn(),
}));
vi.mock("@/hooks/useHostFilesystem", () => ({ useHostFilesystem: vi.fn() }));
vi.mock("@/hooks/useSandboxModelOptions", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxModelOptionsModule>()),
  useSandboxModelOptions: vi.fn(),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  createSession: vi.fn(),
}));
const navigate = vi.fn();
vi.mock("@/lib/routing", async (importOriginal) => {
  const actual = await importOriginal<typeof RoutingModule>();
  return { ...actual, useNavigate: () => navigate };
});

const WORKFLOW: WorkflowDetail = {
  id: "6f1c2b9a4d8e4f30a1b2c3d4e5f60718",
  name: "Fix flaky tests",
  description: "Reruns the suite and files an issue for each flaky test.",
  steps: [],
};
const CLAUDE_CODE = testAgent("ag_claude_native", "claude-native-ui", {
  display_name: "Claude Code",
  harness: "claude-native",
});
const CODEX = testAgent("ag_codex_native", "codex-native-ui", {
  display_name: "Codex",
  harness: "codex-native",
});
const HOME_LISTING: HostDirectoryListing = {
  entries: [
    {
      name: "projects",
      path: "/home/you/projects",
      type: "directory",
      bytes: null,
      modified_at: 0,
    },
  ],
  truncated: false,
};

function setHosts(hosts: Partial<Host>[]) {
  vi.mocked(useHosts).mockReturnValue({
    data: hosts.map((host) => ({ name: "laptop", owner: "you", status: "online", ...host })),
  } as ReturnType<typeof useHosts>);
}

// A server that can launch Modal and Daytona sandboxes.
const SANDBOXES: Partial<ServerInfo> = {
  managed_sandboxes_enabled: true,
  sandbox_provider: "modal",
  sandbox_providers: ["modal", "daytona"],
};

const RUN: WorkflowSessionRequest = { kind: "run", workflow: WORKFLOW };
const CREATE: WorkflowSessionRequest = {
  kind: "create",
  name: "Upgrade a dependency",
  description: "Bump one package and fix what breaks",
};

function renderDialog(
  info: Partial<ServerInfo> = {},
  request: WorkflowSessionRequest = RUN,
  onStarted?: (
    session: Awaited<ReturnType<typeof createSession>>,
    prompt: string | null,
  ) => Promise<void>,
) {
  const onOpenChange = vi.fn();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...info }}>
        <TooltipProvider>
          <MemoryRouter>
            {onStarted ? (
              <WorkflowSessionForm
                request={request}
                onClose={() => onOpenChange(false)}
                onStarted={onStarted}
              />
            ) : (
              <WorkflowSessionDialog request={request} open onOpenChange={onOpenChange} />
            )}
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return { onOpenChange };
}

function setSandboxModels(data: Partial<SandboxModelOptionsModule.SandboxModelOptions>) {
  vi.mocked(useSandboxModelOptions).mockReturnValue({
    data: { models: [], configured: true, status: "ready", ...data },
    isLoading: false,
    isError: false,
  } as unknown as ReturnType<typeof useSandboxModelOptions>);
}

const submit = () => screen.getByTestId("workflow-session-submit");
// Where the dialog keeps each workflow's, and New workflow's, last choices.
const CHOICES = "omnigent:workflow-session-choices";
const PROJECTS = [
  { id: "proj_tests", name: "Tests", icon: "🧪" },
  { id: "proj_reports", name: "Reports" },
];
const createProject = vi.hoisted(() => vi.fn());
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApi>()),
  createProject: (...args: unknown[]) => createProject(...args),
}));
const startedSession = () =>
  vi
    .mocked(createSession)
    .mockResolvedValue({ id: "conv_run" } as Awaited<ReturnType<typeof createSession>>);

describe("WorkflowSessionDialog", () => {
  beforeEach(() => {
    localStorage.clear();
    // A first message queued by an earlier test.
    consumePendingInitialPrompt("conv_run");
    navigate.mockClear();
    vi.mocked(createSession).mockReset();
    createProject.mockReset();
    vi.mocked(useProjects).mockReturnValue({
      data: PROJECTS,
      isSuccess: true,
      isError: false,
    } as ReturnType<typeof useProjects>);
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [CLAUDE_CODE, CODEX],
    } as unknown as ReturnType<typeof useAvailableAgents>);
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [],
      isLoading: false,
    } as unknown as ReturnType<typeof useHostModelOptions>);
    vi.mocked(useHostFilesystem).mockReturnValue({
      data: undefined,
      isLoading: false,
    } as unknown as ReturnType<typeof useHostFilesystem>);
    vi.mocked(useSandboxModelOptions).mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useSandboxModelOptions>);
  });
  afterEach(cleanup);

  it("embeds a planning session and retries a failed link without launching twice", async () => {
    setHosts([{ host_id: "host_1" }]);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    startedSession();
    const attached = vi
      .fn()
      .mockRejectedValueOnce(new Error("Couldn’t attach chat"))
      .mockResolvedValueOnce(undefined);
    renderDialog({}, { kind: "plan", workflow: WORKFLOW }, attached);
    expect(screen.queryByTestId("workflow-session-project")).toBeNull();
    expect(screen.queryByTestId("workflow-session-instructions")).toBeNull();
    expect(submit()).toHaveTextContent("Start planning");
    fireEvent.click(submit());
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t attach chat");
    expect(screen.getByTestId("workflow-session-host")).toBeDisabled();
    expect(screen.getByPlaceholderText("Type a path or browse…")).toBeDisabled();
    expect(screen.getByTestId("workflow-session-agent")).toBeDisabled();
    expect(submit()).toHaveTextContent("Retry");
    const savedChoices = localStorage.getItem(CHOICES);
    fireEvent.click(submit());
    await waitFor(() => expect(attached).toHaveBeenCalledTimes(2));
    expect(createSession).toHaveBeenCalledOnce();
    expect(vi.mocked(createSession).mock.calls[0]![2]?.workflowId).toBeUndefined();
    expect(attached).toHaveBeenLastCalledWith({ id: "conv_run" }, editWorkflowPlanPrompt(WORKFLOW));
    expect(navigate).not.toHaveBeenCalled();
    expect(consumePendingInitialPrompt("conv_run")).toBeNull();
    expect(localStorage.getItem(CHOICES)).toEqual(savedChoices);
  });

  it("leaves a sandbox's durable planning prompt to the server", async () => {
    setHosts([]);
    localStorage.setItem("omnigent:last-host-choice", "sandbox");
    const settings = { modelOverride: "reasoner", reasoningEffort: "minimal" };
    localStorage.setItem(
      CHOICES,
      JSON.stringify({ create: { agentId: CODEX.id, settings: { [CODEX.id]: settings } } }),
    );
    setSandboxModels({
      models: [
        {
          id: "reasoner",
          displayName: "Reasoner",
          isDefault: true,
          supportedReasoningEfforts: [{ reasoningEffort: "minimal" }, { reasoningEffort: "high" }],
        },
      ],
    });
    startedSession();
    const attached = vi.fn().mockResolvedValue(undefined);
    renderDialog(
      { ...SANDBOXES, durable_initial_input: true },
      { kind: "plan", workflow: WORKFLOW },
      attached,
    );
    expect(screen.getByLabelText("Reasoning effort")).toHaveTextContent("Minimal");
    fireEvent.click(submit());
    await waitFor(() => expect(attached).toHaveBeenCalledWith({ id: "conv_run" }, null));
    expect(vi.mocked(createSession).mock.calls[0]![2]).toMatchObject(settings);
    expect(vi.mocked(createSession).mock.calls[0]![2]?.initialInput).toMatchObject({
      type: "message",
      data: { content: [{ type: "input_text", text: editWorkflowPlanPrompt(WORKFLOW) }] },
    });
    expect(navigate).not.toHaveBeenCalled();
  });

  it("starts a new chat for a saved plan with an edit request", async () => {
    setHosts([{ host_id: "host_1" }]);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    startedSession();
    const attached = vi.fn().mockResolvedValue(undefined);
    renderDialog(
      {},
      {
        kind: "plan",
        workflow: {
          ...WORKFLOW,
          steps: [{ id: "rerun", name: "Rerun the suite", goal: null, depends_on: [] }],
        },
      },
      attached,
    );
    fireEvent.click(submit());
    await waitFor(() =>
      expect(attached).toHaveBeenCalledWith(
        { id: "conv_run" },
        expect.stringContaining(`Help me edit the reusable workflow "${WORKFLOW.name}"`),
      ),
    );
  });

  it("starts a session where the new-session page last ran, with the run request first", async () => {
    setHosts([
      { host_id: "host_1", name: "desk" },
      { host_id: "host_2", name: "laptop" },
    ]);
    localStorage.setItem("omnigent:last-host-choice", "host_2");
    localStorage.setItem(
      "omnigent:recent-workspaces",
      JSON.stringify({ host_2: ["/home/you/app"] }),
    );
    localStorage.setItem("omnigent:last-agent-id", CODEX.id);
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [
        {
          id: "reasoner",
          displayName: "Reasoner",
          isDefault: true,
          supportedReasoningEfforts: [{ reasoningEffort: "low" }, { reasoningEffort: "high" }],
        },
      ],
      isLoading: false,
    } as ReturnType<typeof useHostModelOptions>);
    vi.mocked(createSession).mockResolvedValue({ id: "conv_run" } as Awaited<
      ReturnType<typeof createSession>
    >);
    const { onOpenChange } = renderDialog();

    expect(screen.getByTestId("workflow-session-host")).toHaveTextContent("laptop");
    expect(screen.getByPlaceholderText("Type a path or browse…")).toHaveValue("/home/you/app");
    expect(screen.getByTestId("workflow-session-agent")).toHaveTextContent("Codex");
    // The run request stays out of the field, which only adds to it.
    const instructions = screen.getByLabelText("Additional instructions");
    expect(instructions).toHaveValue("");
    expect(instructions).toHaveAttribute(
      "placeholder",
      "Optional. Instructions to customize the workflow.",
    );
    expect(submit()).toBeEnabled();

    fireEvent.click(screen.getByLabelText("Reasoning effort"));
    expect(screen.queryByRole("option", { name: "Max" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "High" }));
    fireEvent.change(instructions, { target: { value: "Run it on the flaky suite only." } });
    fireEvent.click(submit());

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_run"));
    expect(vi.mocked(createSession).mock.calls[0]![2]).not.toHaveProperty(
      "title",
      expect.anything(),
    );
    expect(createSession).toHaveBeenCalledWith(CODEX.id, [], {
      workflowId: WORKFLOW.id,
      hostId: "host_2",
      workspace: "/home/you/app",
      labels: nativeWrapperLabelsForAgent(CODEX),
      terminalLaunchArgs: undefined,
      modelOverride: undefined,
      reasoningEffort: "high",
    });
    expect(consumePendingInitialPrompt("conv_run")).toEqual({
      text: runSavedWorkflowPrompt(WORKFLOW, "Run it on the flaky suite only."),
      skill: null,
      files: [],
    });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("starts with the project, host, directory, agent and settings it last used", async () => {
    setHosts([
      { host_id: "host_1", name: "desk" },
      { host_id: "host_2", name: "laptop" },
    ]);
    // The new-session page last ran elsewhere; this dialog's own last session wins.
    localStorage.setItem("omnigent:last-host-choice", "host_1");
    localStorage.setItem("omnigent:last-agent-id", CODEX.id);
    localStorage.setItem(
      "omnigent:recent-workspaces",
      JSON.stringify({ host_2: ["/home/you/app", "/home/you/other"] }),
    );
    const settings = {
      modelOverride: "opus",
      reasoningEffort: "high",
      terminalLaunchArgs: ["--permission-mode", "acceptEdits"],
    };
    const choices = {
      projectId: "proj_tests",
      target: "host_2",
      workspaces: { host_2: "/home/you/other" },
      repos: null,
      agentId: CLAUDE_CODE.id,
      settings: { [CLAUDE_CODE.id]: settings },
    };
    localStorage.setItem(CHOICES, JSON.stringify({ [`run:${WORKFLOW.id}`]: choices }));
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [
        { id: "opus", displayName: "Opus" },
        { id: "sonnet", displayName: "Sonnet", isDefault: true },
      ],
      isLoading: false,
    } as unknown as ReturnType<typeof useHostModelOptions>);
    startedSession();
    renderDialog();

    expect(screen.getByTestId("workflow-session-project")).toHaveTextContent("Tests");
    expect(screen.getByTestId("workflow-session-host")).toHaveTextContent("laptop");
    expect(screen.getByPlaceholderText("Type a path or browse…")).toHaveValue("/home/you/other");
    expect(screen.getByTestId("workflow-session-agent")).toHaveTextContent("Claude Code");
    expect(screen.getByTestId("fork-session-config-model")).toHaveTextContent("Opus");
    fireEvent.click(submit());

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_run"));
    expect(vi.mocked(createSession).mock.calls[0]![2]).toMatchObject({
      projectId: "proj_tests",
      hostId: "host_2",
      workspace: "/home/you/other",
      ...settings,
    });
    expect(consumePendingInitialPrompt("conv_run")?.text).toBe(runSavedWorkflowPrompt(WORKFLOW));
    // What this run started with becomes this workflow's next defaults.
    expect(JSON.parse(localStorage.getItem(CHOICES)!)).toEqual({
      [`run:${WORKFLOW.id}`]: choices,
    });
  });

  describe("while remembered agents are still being looked up", () => {
    /** The hook's answer: `status` says where each stored id that no listed agent has stands. */
    function mockAgentLookup(statuses: Record<string, "found" | "absent" | "pending">) {
      vi.mocked(useAvailableAgents).mockReturnValue({
        data: [CLAUDE_CODE, CODEX],
        pinnedAgentStatus: {
          [CLAUDE_CODE.id]: "found",
          [CODEX.id]: "found",
          ...statuses,
        },
      } as unknown as ReturnType<typeof useAvailableAgents>);
    }

    function rememberAgents(workflowAgentId: string | null, lastAgentId: string) {
      setHosts([{ host_id: "host_1", name: "desk" }]);
      localStorage.setItem("omnigent:last-host-choice", "host_1");
      localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
      localStorage.setItem("omnigent:last-agent-id", lastAgentId);
      if (workflowAgentId !== null) {
        localStorage.setItem(
          CHOICES,
          JSON.stringify({
            [`run:${WORKFLOW.id}`]: {
              projectId: null,
              target: "host_1",
              workspaces: { host_1: "/srv/app" },
              repos: null,
              agentId: workflowAgentId,
              settings: {},
            },
          }),
        );
      }
    }

    it("keeps the workflow's own agent when only the global preference is unresolved", () => {
      rememberAgents(CODEX.id, "ag_only_in_a_session");
      mockAgentLookup({ ag_only_in_a_session: "pending" });
      renderDialog();

      expect(screen.getByTestId("workflow-session-agent")).toHaveTextContent("Codex");
      expect(submit()).toBeEnabled();
    });

    it.each(["pending"] as const)(
      "runs no other agent in place of a remembered one that is %s",
      (status) => {
        rememberAgents(null, "ag_only_in_a_session");
        mockAgentLookup({ ag_only_in_a_session: status });
        renderDialog();

        expect(screen.getByTestId("workflow-session-agent")).not.toHaveTextContent("Claude Code");
        expect(screen.getByTestId("workflow-session-agent")).not.toHaveTextContent("Codex");
        expect(submit()).toBeDisabled();
      },
    );

    it("reports the workflow's own agent as unavailable and needs another pick", async () => {
      // The global preference is available, but must not run in the workflow's place.
      rememberAgents("ag_gone", CODEX.id);
      mockAgentLookup({ ag_gone: "absent" });
      startedSession();
      renderDialog();

      expect(screen.getByTestId("workflow-session-agent-unavailable")).toHaveTextContent(
        "no longer available",
      );
      expect(screen.getByTestId("workflow-session-agent")).not.toHaveTextContent("Codex");
      expect(submit()).toBeDisabled();

      fireEvent.keyDown(screen.getByTestId("workflow-session-agent"), { key: "Enter" });
      fireEvent.click(await screen.findByRole("option", { name: "Claude Code" }));
      expect(screen.queryByTestId("workflow-session-agent-unavailable")).toBeNull();
      expect(submit()).toBeEnabled();
    });

    it("falls back to the default when only the global preference is unavailable", () => {
      rememberAgents(null, "ag_gone");
      mockAgentLookup({ ag_gone: "absent" });
      renderDialog();

      expect(screen.queryByTestId("workflow-session-agent-unavailable")).toBeNull();
      expect(submit()).toBeEnabled();
    });
  });

  it("remembers a picked project per workflow, including clearing it", async () => {
    setHosts([{ host_id: "host_1" }]);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    startedSession();
    renderDialog();
    expect(screen.getByTestId("workflow-session-project")).toHaveTextContent("No project");
    fireEvent.keyDown(screen.getByTestId("workflow-session-project"), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Tests" }));
    fireEvent.click(submit());
    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(1));
    expect(vi.mocked(createSession).mock.calls[0]![2]).toMatchObject({ projectId: "proj_tests" });
    expect(createProject).not.toHaveBeenCalled();
    expect(JSON.parse(localStorage.getItem(CHOICES)!)[`run:${WORKFLOW.id}`].projectId).toBe(
      "proj_tests",
    );

    cleanup();
    renderDialog({}, { kind: "run", workflow: { ...WORKFLOW, id: "another-workflow" } });
    expect(screen.getByTestId("workflow-session-project")).toHaveTextContent("No project");

    cleanup();
    vi.mocked(useProjects).mockReturnValue({
      data: [{ ...PROJECTS[0], name: "QA" }],
      isSuccess: true,
      isError: false,
    } as ReturnType<typeof useProjects>);
    renderDialog();
    expect(screen.getByTestId("workflow-session-project")).toHaveTextContent("QA");
    fireEvent.keyDown(screen.getByTestId("workflow-session-project"), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: /Remove from QA/ }));
    fireEvent.click(submit());
    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(2));
    expect(vi.mocked(createSession).mock.calls[1]![2]?.projectId).toBeUndefined();

    cleanup();
    renderDialog();
    expect(screen.getByTestId("workflow-session-project")).toHaveTextContent("No project");
  });

  it.each([false, true])(
    "creates or recovers a typed project before launching a sandbox (conflict=%s)",
    async (conflict) => {
      setHosts([]);
      createProject.mockResolvedValue({ id: "proj_new", name: "Release checks" });
      if (conflict) {
        createProject.mockRejectedValueOnce(new ApiError("Project exists", 409, null));
        const fetchSpy = vi
          .spyOn(identity, "authenticatedFetch")
          .mockResolvedValueOnce(
            Response.json({ data: [{ id: "proj_new", name: "Release checks" }] }),
          );
        onTestFinished(() => fetchSpy.mockRestore());
      }
      startedSession();
      renderDialog(SANDBOXES);
      fireEvent.keyDown(screen.getByTestId("workflow-session-project"), { key: "Enter" });
      fireEvent.change(await screen.findByLabelText("Search or create project"), {
        target: { value: "Release checks" },
      });
      fireEvent.click(await screen.findByRole("menuitem", { name: /Create Release checks/ }));
      await waitFor(() =>
        expect(screen.getByTestId("workflow-session-project")).toHaveTextContent("Release checks"),
      );
      fireEvent.click(submit());
      await waitFor(() => expect(navigate).toHaveBeenCalled());
      expect(createProject).toHaveBeenCalledWith("Release checks");
      expect(createProject).toHaveBeenCalledTimes(1);
      if (conflict) expect(identity.authenticatedFetch).toHaveBeenCalledWith("/v1/projects");
      expect(vi.mocked(createSession).mock.calls[0]![2]).toMatchObject({
        projectId: "proj_new",
        sandbox: { provider: "modal" },
      });
      expect(JSON.parse(localStorage.getItem(CHOICES)!)[`run:${WORKFLOW.id}`].projectId).toBe(
        "proj_new",
      );
    },
  );

  it.each([
    { state: "loading", isSuccess: false, isError: false, label: "Loading…" },
    { state: "unavailable", isSuccess: false, isError: true, label: "Project unavailable" },
    { state: "deleted", isSuccess: true, isError: false, label: "No project" },
  ])("handles a remembered project that is $state", async ({ isSuccess, isError, label }) => {
    setHosts([{ host_id: "host_1" }]);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    localStorage.setItem(
      CHOICES,
      JSON.stringify({ [`run:${WORKFLOW.id}`]: { projectId: "proj_missing" } }),
    );
    vi.mocked(useProjects).mockReturnValue({
      data: [],
      isSuccess,
      isError,
    } as unknown as ReturnType<typeof useProjects>);
    startedSession();
    renderDialog();
    expect(screen.getByTestId("workflow-session-project")).toHaveTextContent(label);
    if (!isSuccess) {
      expect(submit()).toBeDisabled();
      fireEvent.keyDown(screen.getByTestId("workflow-session-project"), { key: "Enter" });
      fireEvent.click(await screen.findByRole("menuitem", { name: "No project" }));
    }
    expect(submit()).toBeEnabled();
    fireEvent.click(submit());
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(vi.mocked(createSession).mock.calls[0]![2]?.projectId).toBeUndefined();
    expect(createProject).not.toHaveBeenCalled();
  });

  it("keeps each workflow's choices, and New workflow's, to themselves", async () => {
    setHosts([
      { host_id: "host_1", name: "desk" },
      { host_id: "host_2", name: "laptop" },
    ]);
    localStorage.setItem("omnigent:last-host-choice", "host_1");
    localStorage.setItem("omnigent:last-agent-id", CLAUDE_CODE.id);
    const recents = JSON.stringify({ host_1: ["/srv/app"] });
    localStorage.setItem("omnigent:recent-workspaces", recents);
    const elsewhere = (workspace: string) => ({
      target: "host_2",
      workspaces: { host_2: workspace },
      repos: null,
      agentId: CODEX.id,
      settings: {},
    });
    const others = { create: elsewhere("/drafts"), "run:another-workflow": elsewhere("/other") };
    localStorage.setItem(CHOICES, JSON.stringify(others));
    startedSession();
    renderDialog();

    // Nothing remembered for this workflow: the new-session page's choices, not another scope's.
    expect(screen.getByTestId("workflow-session-host")).toHaveTextContent("desk");
    expect(screen.getByPlaceholderText("Type a path or browse…")).toHaveValue("/srv/app");
    expect(screen.getByTestId("workflow-session-agent")).toHaveTextContent("Claude Code");
    fireEvent.click(submit());
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    consumePendingInitialPrompt("conv_run");

    const stored = JSON.parse(localStorage.getItem(CHOICES)!);
    expect(stored).toMatchObject({ ...others, [`run:${WORKFLOW.id}`]: { target: "host_1" } });
    // Nor does a run change the new-session page's recent directories.
    expect(localStorage.getItem("omnigent:recent-workspaces")).toBe(recents);

    cleanup();
    renderDialog({}, CREATE);
    expect(screen.getByTestId("workflow-session-host")).toHaveTextContent("laptop");
    expect(screen.getByPlaceholderText("Type a path or browse…")).toHaveValue("/drafts");
    expect(screen.getByTestId("workflow-session-agent")).toHaveTextContent("Codex");
  });

  it("keeps the dialog open with the server's reason when the session can't start", async () => {
    setHosts([{ host_id: "host_1" }]);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    const previous = JSON.stringify({ [`run:${WORKFLOW.id}`]: { projectId: "proj_tests" } });
    localStorage.setItem(CHOICES, previous);
    vi.mocked(createSession).mockRejectedValue(new Error("Host is busy"));
    const { onOpenChange } = renderDialog();

    fireEvent.keyDown(screen.getByTestId("workflow-session-project"), { key: "Enter" });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Reports" }));
    fireEvent.click(submit());

    expect(await screen.findByTestId("workflow-session-error")).toHaveTextContent("Host is busy");
    expect(navigate).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(submit()).toBeEnabled();
    expect(localStorage.getItem(CHOICES)).toBe(previous);
  });

  it("defaults a planning session to the host home when no directory was used", async () => {
    setHosts([{ host_id: "host_1" }]);
    vi.mocked(useHostFilesystem).mockReturnValue({
      data: HOME_LISTING,
      isLoading: false,
    } as unknown as ReturnType<typeof useHostFilesystem>);
    startedSession();
    const attached = vi.fn().mockResolvedValue(undefined);
    renderDialog({}, { kind: "plan", workflow: WORKFLOW }, attached);

    expect(screen.getByPlaceholderText("Type a path or browse…")).toHaveValue("/home/you");
    fireEvent.click(submit());
    await waitFor(() => expect(attached).toHaveBeenCalled());
    expect(vi.mocked(createSession).mock.calls[0]![2]).toMatchObject({
      hostId: "host_1",
      workspace: "/home/you",
    });
  });

  it("preserves typed directories while home loads and requires an absolute path", () => {
    setHosts([{ host_id: "host_1" }]);
    renderDialog();

    const directory = screen.getByPlaceholderText("Type a path or browse…");
    expect(directory).toHaveValue("");
    expect(submit()).toBeDisabled();

    fireEvent.change(directory, { target: { value: "projects/app" } });
    expect(screen.getByText(/Enter an absolute path/)).toBeInTheDocument();
    expect(submit()).toBeDisabled();

    fireEvent.change(directory, { target: { value: "/srv/app" } });
    expect(screen.queryByText(/Enter an absolute path/)).toBeNull();
    expect(submit()).toBeEnabled();

    vi.mocked(useHostFilesystem).mockReturnValue({
      data: HOME_LISTING,
      isLoading: false,
    } as unknown as ReturnType<typeof useHostFilesystem>);
    fireEvent.change(screen.getByTestId("workflow-session-instructions"), {
      target: { value: "Only check the current branch." },
    });
    expect(directory).toHaveValue("/srv/app");

    fireEvent.change(directory, { target: { value: "" } });
    expect(directory).toHaveValue("");
    expect(submit()).toBeDisabled();
  });

  it("shows how to connect a host when none is online", () => {
    setHosts([{ host_id: "host_1", status: "offline" }]);
    renderDialog();

    expect(
      screen.getByText("No hosts online. Reconnect one from your terminal:"),
    ).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Type a path or browse…")).toBeNull();
    expect(submit()).toBeDisabled();
  });

  it("runs in the sandbox the new-session page last used, cloning its last repositories", async () => {
    setHosts([{ host_id: "host_1" }]);
    localStorage.setItem("omnigent:last-host-choice", "__sandbox__");
    localStorage.setItem("omnigent:last-sandbox-provider", "daytona");
    localStorage.setItem(
      "omnigent:last-sandbox-repos",
      JSON.stringify([{ url: "https://github.com/example/app", branch: "main" }]),
    );
    localStorage.setItem("omnigent:last-agent-id", CLAUDE_CODE.id);
    startedSession();
    renderDialog({
      ...SANDBOXES,
      durable_initial_input: true,
      request_managed_sandbox_host_id: true,
    });

    expect(screen.getByTestId("workflow-session-host")).toHaveTextContent("Daytona Sandbox");
    expect(screen.queryByPlaceholderText("Type a path or browse…")).toBeNull();
    expect(screen.getByTestId("workflow-session-sandbox-repo-row")).toHaveTextContent("app");
    fireEvent.click(submit());

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_run"));
    expect(createSession).toHaveBeenCalledWith(CLAUDE_CODE.id, [], {
      workflowId: WORKFLOW.id,
      sandbox: {
        provider: "daytona",
        workspaces: ["https://github.com/example/app#main"],
        hostId: expect.stringMatching(/^[0-9a-f]{32}$/),
      },
      // This server sends the first message itself once the sandbox is up.
      initialInput: {
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: runSavedWorkflowPrompt(WORKFLOW) }],
        },
      },
      labels: nativeWrapperLabelsForAgent(CLAUDE_CODE),
    });
    expect(consumePendingInitialPrompt("conv_run")).toBeNull();
  });

  it("starts on a sandbox when no host is online, sending the first message from the page", async () => {
    setHosts([{ host_id: "host_1", status: "offline" }]);
    startedSession();
    renderDialog(SANDBOXES);

    expect(screen.getByTestId("workflow-session-host")).toHaveTextContent("Modal Sandbox");
    expect(screen.queryByText(/Reconnect one from your terminal/)).toBeNull();
    expect(screen.getByText(/starts in an empty workspace/)).toBeInTheDocument();
    fireEvent.click(submit());

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_run"));
    expect(vi.mocked(createSession).mock.calls[0]![2]).toMatchObject({
      sandbox: { provider: "modal", workspaces: [] },
      initialInput: undefined,
    });
    expect(consumePendingInitialPrompt("conv_run")).toEqual({
      text: runSavedWorkflowPrompt(WORKFLOW),
      skill: null,
      files: [],
    });
  });

  it("waits for a typed repository URL to be added or cleared", () => {
    setHosts([]);
    renderDialog(SANDBOXES);

    fireEvent.change(screen.getByTestId("workflow-session-sandbox-repo-input"), {
      target: { value: "https://github.com/example/app" },
    });
    expect(screen.getByText("Add or clear the repository URL to run.")).toBeInTheDocument();
    expect(submit()).toBeDisabled();

    fireEvent.click(screen.getByTestId("workflow-session-sandbox-repo-add"));
    expect(screen.getByTestId("workflow-session-sandbox-repo-row")).toHaveTextContent("app");
    expect(submit()).toBeEnabled();
  });

  it("lists the sandbox's models, and blocks an agent it can't run", () => {
    setHosts([]);
    localStorage.setItem("omnigent:last-agent-id", CLAUDE_CODE.id);
    const catalog = { sandbox_provider_capabilities: { modal: { default_models: true } } };
    setSandboxModels({ models: [{ id: "sonnet", displayName: "Sonnet 4.5", isDefault: true }] });
    renderDialog({ ...SANDBOXES, ...catalog });

    expect(screen.getByTestId("fork-session-config-model")).toHaveTextContent("Sonnet 4.5");
    expect(submit()).toBeEnabled();

    cleanup();
    setSandboxModels({ status: "unsupported", error: "No sandbox model can run Claude Code." });
    renderDialog({ ...SANDBOXES, ...catalog });

    expect(screen.getByText("No sandbox model can run Claude Code.")).toBeInTheDocument();
    expect(submit()).toBeDisabled();
  });

  it("asks for a plan review only when its box is checked", async () => {
    setHosts([{ host_id: "host_1" }]);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    startedSession();
    renderDialog();

    expect(screen.getByTestId("workflow-session-review-plan")).not.toBeChecked();
    fireEvent.click(submit());
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(consumePendingInitialPrompt("conv_run")?.text).toBe(runSavedWorkflowPrompt(WORKFLOW));

    // The review request comes last, after the run's additional instructions.
    cleanup();
    renderDialog();
    fireEvent.change(screen.getByLabelText("Additional instructions"), {
      target: { value: "Only the upload tests." },
    });
    fireEvent.click(screen.getByTestId("workflow-session-review-plan"));
    fireEvent.click(submit());
    await waitFor(() => expect(navigate).toHaveBeenCalledTimes(2));
    expect(consumePendingInitialPrompt("conv_run")?.text).toBe(
      `${runSavedWorkflowPrompt(WORKFLOW, "Only the upload tests.")}\n\n${REVIEW_PLAN_FIRST}`,
    );
  });

  it("starts the session that drafts a new workflow, from New workflow", async () => {
    setHosts([{ host_id: "host_1" }]);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    startedSession();
    renderDialog({}, CREATE);

    expect(screen.getByRole("dialog", { name: "New workflow" })).toBeInTheDocument();
    expect(screen.getByLabelText("Instructions")).toHaveValue(
      createWorkflowPrompt("Upgrade a dependency", "Bump one package and fix what breaks"),
    );
    // Drafting has no plan to review.
    expect(screen.queryByTestId("workflow-session-review-plan")).toBeNull();
    expect(submit()).toHaveTextContent("Create");
    fireEvent.click(submit());

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_run"));
    expect(vi.mocked(createSession).mock.calls[0]![2]).toMatchObject({
      title: "Create workflow: Upgrade a dependency",
      hostId: "host_1",
      workspace: "/srv/app",
    });
    expect(consumePendingInitialPrompt("conv_run")?.text).toBe(
      createWorkflowPrompt("Upgrade a dependency", "Bump one package and fix what breaks"),
    );
  });

  it("still asks where New workflow runs with no host online", () => {
    setHosts([]);
    renderDialog({}, CREATE);

    expect(screen.getByRole("dialog", { name: "New workflow" })).toBeInTheDocument();
    expect(
      screen.getByText("No hosts connected yet. Connect one from your terminal:"),
    ).toBeInTheDocument();
    expect(submit()).toBeDisabled();
  });
});
