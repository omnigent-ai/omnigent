import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useHostFilesystem } from "@/hooks/useHostFilesystem";
import { type Host, useHostModelOptions, useHosts } from "@/hooks/useHosts";
import { useSandboxModelOptions } from "@/hooks/useSandboxModelOptions";
import type * as SandboxModelOptionsModule from "@/hooks/useSandboxModelOptions";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { sdkCodingAgentIdFor } from "@/lib/nativeCodingAgents";
import { createSession } from "@/lib/sessionsApi";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import { consumePendingInitialPrompt } from "@/store/chatStore";
import { testAgent } from "@/test/agentFixtures";

import {
  SessionStartNotices,
  SessionStartPickers,
  SessionStartWorkspaceBar,
} from "./SessionStartControls";
import { useSessionStart } from "./SessionStartFields";

vi.mock("@/hooks/useHosts", () => ({ useHosts: vi.fn(), useHostModelOptions: vi.fn() }));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: vi.fn(),
  // The agent menu warms each row's details as it opens.
  prefetchAvailableAgentDetails: vi.fn(),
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

const CLAUDE_CODE = testAgent("ag_claude_native", "claude-native-ui", {
  display_name: "Claude Code",
  harness: "claude-native",
});
const CODEX = testAgent("ag_codex_native", "codex-native-ui", {
  display_name: "Codex",
  harness: "codex-native",
});
const SCOPE = "space-build";
const CHOICES = "omnigent:workflow-session-choices";

function setHosts(hosts: Partial<Host>[]) {
  vi.mocked(useHosts).mockReturnValue({
    data: hosts.map((host) => ({ name: "laptop", owner: "you", status: "online", ...host })),
  } as ReturnType<typeof useHosts>);
}

/** A form that starts a session from the controls, as New space does. */
function Form({ text = "Build it" }: { text?: string }) {
  const start = useSessionStart(SCOPE);
  return (
    <>
      <SessionStartWorkspaceBar start={start} testIdPrefix="start" />
      <SessionStartPickers start={start} testIdPrefix="start" />
      <SessionStartNotices start={start} testIdPrefix="start" />
      <button
        type="button"
        disabled={!start.ready}
        onClick={() => void start.create({ text, sendsTextOnOpen: text !== "" })}
      >
        Start
      </button>
    </>
  );
}

function renderForm(info: Partial<ServerInfo> = {}, text?: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...info }}>
        <TooltipProvider>
          <MemoryRouter>
            <Form text={text} />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

const startButton = () => screen.getByRole("button", { name: "Start" });
const created = () => vi.mocked(createSession).mock.calls[0]!;

describe("the session-start controls", () => {
  beforeEach(() => {
    localStorage.clear();
    consumePendingInitialPrompt("conv_new");
    vi.mocked(createSession)
      .mockReset()
      .mockResolvedValue({ id: "conv_new" } as Awaited<ReturnType<typeof createSession>>);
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

  it("shows the host, directory, permission and agent with the composer's controls, and starts with them", async () => {
    setHosts([{ host_id: "host_1", name: "desk" }]);
    localStorage.setItem(
      "omnigent:recent-workspaces",
      JSON.stringify({ host_1: ["/home/you/app", "/home/you/other"] }),
    );
    renderForm();

    expect(screen.getByTestId("start-host")).toHaveAccessibleName("Host: desk, Online");
    expect(screen.getByTestId("start-host-status")).toHaveAttribute("data-status", "online");
    const directory = screen.getByTestId("start-workspace");
    expect(directory).toHaveAccessibleName("Working directory: /home/you/app");
    expect(directory).toHaveTextContent("app");
    expect(screen.getByTestId("start-permission-chip")).toHaveAccessibleName(
      "Permission mode: Manual",
    );
    // The agent shows as its icon beside its model, as in the composer; its name is the label.
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Claude Code/);

    // Another recent directory, from the directory chip's menu.
    fireEvent.click(directory);
    fireEvent.click(screen.getByTestId("recent-workspace-select-1"));
    expect(screen.getByTestId("start-workspace")).toHaveAccessibleName(
      "Working directory: /home/you/other",
    );
    fireEvent.pointerDown(screen.getByTestId("start-permission-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("start-permission-option-auto"));
    expect(screen.getByTestId("start-permission-chip")).toHaveAccessibleName(
      "Permission mode: Auto",
    );
    fireEvent.click(startButton());

    await waitFor(() => expect(createSession).toHaveBeenCalled());
    expect(created()[0]).toBe(CLAUDE_CODE.id);
    expect(created()[2]).toMatchObject({
      hostId: "host_1",
      workspace: "/home/you/other",
      terminalLaunchArgs: ["--permission-mode", "auto"],
    });
    expect(consumePendingInitialPrompt("conv_new")?.text).toBe("Build it");
  });

  it("picks another online host from the host menu, and offers no offline one", async () => {
    setHosts([
      { host_id: "host_1", name: "desk" },
      { host_id: "host_2", name: "laptop" },
      { host_id: "host_3", name: "old box", status: "offline" },
    ]);
    localStorage.setItem(
      "omnigent:recent-workspaces",
      JSON.stringify({ host_1: ["/home/you/app"], host_2: ["/srv/site"] }),
    );
    renderForm();
    expect(screen.getByTestId("start-host")).toHaveAccessibleName("Host: desk, Online");

    fireEvent.pointerDown(screen.getByTestId("start-host"), { button: 0 });
    const menu = screen.getByTestId("start-host-menu");
    expect(within(menu).getByTestId("start-host-host_3")).toHaveAttribute("data-disabled");
    fireEvent.click(within(menu).getByTestId("start-host-host_2"));

    expect(screen.getByTestId("start-host")).toHaveAccessibleName("Host: laptop, Online");
    // The directory follows the host: the one last used there.
    expect(screen.getByTestId("start-workspace")).toHaveAccessibleName(
      "Working directory: /srv/site",
    );
    fireEvent.click(startButton());
    await waitFor(() => expect(createSession).toHaveBeenCalled());
    expect(created()[2]).toMatchObject({ hostId: "host_2", workspace: "/srv/site" });
  });

  it("starts the SDK agent, without terminal labels, in SDK mode, even before the mode has loaded", async () => {
    setHosts([{ host_id: "host_1", name: "desk" }]);
    localStorage.setItem(
      "omnigent:recent-workspaces",
      JSON.stringify({ host_1: ["/home/you/app"] }),
    );
    const agent = { ...CLAUDE_CODE, builtin: true };
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [agent],
    } as unknown as ReturnType<typeof useAvailableAgents>);
    let respond!: (response: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            respond = resolve;
          }),
      ),
    );
    renderForm({ coding_agent_mode: true });
    fireEvent.click(startButton());
    await Promise.resolve();
    expect(createSession).not.toHaveBeenCalled();

    respond(Response.json({ mode: "sdk" }));
    await waitFor(() => expect(createSession).toHaveBeenCalled());
    expect(created()[0]).toBe(sdkCodingAgentIdFor(agent));
    expect(created()[2]?.labels).toEqual({});
    vi.unstubAllGlobals();
  });

  /** Opens the agent menu's settings page for `agentId`, through its Edit control. */
  function openAgentSettings(agentId: string) {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    const edit = screen.getByTestId(`new-chat-landing-agent-config-${agentId}`);
    fireEvent.pointerDown(edit, { button: 0 });
    fireEvent.click(edit);
  }

  it("starts a model picked on one host over on a host that lists other models", async () => {
    setHosts([
      { host_id: "host_1", name: "desk" },
      { host_id: "host_2", name: "laptop" },
    ]);
    localStorage.setItem(
      "omnigent:recent-workspaces",
      JSON.stringify({ host_1: ["/home/you/app"], host_2: ["/srv/site"] }),
    );
    vi.mocked(useHostModelOptions).mockImplementation(
      (hostId) =>
        ({
          data:
            hostId === "host_1"
              ? [{ id: "alpha", displayName: "Alpha" }]
              : [{ id: "beta", displayName: "Beta" }],
          isLoading: false,
        }) as ReturnType<typeof useHostModelOptions>,
    );
    renderForm();
    openAgentSettings(CLAUDE_CODE.id);
    fireEvent.click(screen.getByTestId("start-model-alpha"));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent("Alpha");

    fireEvent.pointerDown(screen.getByTestId("start-host"), { button: 0 });
    fireEvent.click(screen.getByTestId("start-host-host_2"));

    // The other host has no such model: the pick is not sent there.
    expect(screen.getByTestId("new-chat-landing-agent-select")).not.toHaveTextContent("Alpha");
    fireEvent.click(startButton());
    await waitFor(() => expect(createSession).toHaveBeenCalled());
    expect(created()[2]).toMatchObject({ hostId: "host_2", modelOverride: undefined });
  });

  it("opens another agent's settings from the menu, selecting it with its own settings", () => {
    setHosts([{ host_id: "host_1", name: "desk" }]);
    localStorage.setItem(
      "omnigent:recent-workspaces",
      JSON.stringify({ host_1: ["/home/you/app"] }),
    );
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [{ id: "reasoner", displayName: "Reasoner" }],
      isLoading: false,
    } as ReturnType<typeof useHostModelOptions>);
    renderForm();
    // A permission mode picked for the first agent is not the next one's.
    fireEvent.pointerDown(screen.getByTestId("start-permission-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("start-permission-option-auto"));

    openAgentSettings(CODEX.id);

    // The menu stays open on the settings of the agent it just selected.
    expect(screen.getByTestId("start-model-reasoner")).toBeVisible();
    expect(screen.getByTestId("start-permission-chip")).toHaveAccessibleName("Approval: Default");

    // Back on the first agent, its settings start over rather than keep the earlier pick.
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${CLAUDE_CODE.id}`));
    expect(screen.getByTestId("start-permission-chip")).toHaveAccessibleName(
      "Permission mode: Manual",
    );
  });

  it("shows the agent's model beside it and its own permission choices, from what was last used", async () => {
    setHosts([{ host_id: "host_1", name: "desk" }]);
    localStorage.setItem(
      CHOICES,
      JSON.stringify({
        [SCOPE]: {
          projectId: null,
          target: "host_1",
          workspaces: { host_1: "/home/you/app" },
          repos: null,
          agentId: CODEX.id,
          settings: { [CODEX.id]: { modelOverride: "reasoner", reasoningEffort: "high" } },
        },
      }),
    );
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [
        {
          id: "reasoner",
          displayName: "Reasoner",
          supportedReasoningEfforts: [{ reasoningEffort: "low" }, { reasoningEffort: "high" }],
        },
      ],
      isLoading: false,
    } as ReturnType<typeof useHostModelOptions>);
    renderForm();

    const agent = screen.getByTestId("new-chat-landing-agent-select");
    expect(agent).toHaveTextContent("Reasoner");
    expect(agent).toHaveTextContent("High");
    // Codex has approval modes where Claude Code has permission modes.
    expect(screen.getByTestId("start-permission-chip")).toHaveAccessibleName("Approval: Default");
    fireEvent.click(startButton());

    await waitFor(() => expect(createSession).toHaveBeenCalled());
    expect(created()[0]).toBe(CODEX.id);
    expect(created()[2]).toMatchObject({ modelOverride: "reasoner", reasoningEffort: "high" });
  });

  it("offers a sandbox's repositories in place of a directory", () => {
    setHosts([]);
    renderForm({
      managed_sandboxes_enabled: true,
      sandbox_provider: "modal",
      sandbox_providers: ["modal"],
    });

    expect(screen.getByTestId("start-host")).toHaveAccessibleName(/^Host: /);
    expect(screen.queryByTestId("start-host-status")).toBeNull();
    expect(screen.getByTestId("start-repositories")).toHaveAccessibleName(
      "Sandbox repositories: None selected",
    );
    expect(screen.queryByTestId("start-workspace")).toBeNull();
  });

  it.each([
    ["sends its first message as the sandbox's initial input", "Build it", true],
    ["sends no initial input for a start with no first message", "", false],
  ])("%s", async (_name, text, sendsInput) => {
    setHosts([]);
    renderForm(
      {
        managed_sandboxes_enabled: true,
        sandbox_provider: "modal",
        sandbox_providers: ["modal"],
        durable_initial_input: true,
      },
      text,
    );

    await waitFor(() => expect(startButton()).toBeEnabled());
    fireEvent.click(startButton());

    await waitFor(() => expect(createSession).toHaveBeenCalledOnce());
    const options = created()[2];
    expect(options?.sandbox).toBeDefined();
    if (sendsInput) {
      expect(options?.initialInput).toMatchObject({
        type: "message",
        data: { content: [{ type: "input_text", text }] },
      });
    } else {
      expect(options?.initialInput).toBeUndefined();
    }
  });

  it("says how to connect a host when there is nowhere to run, and can't start", () => {
    setHosts([]);
    renderForm();

    expect(
      screen.getByText("No hosts connected yet. Connect one from your terminal:"),
    ).toBeVisible();
    expect(screen.getByTestId("start-workspace")).toBeDisabled();
    expect(startButton()).toBeDisabled();
  });
});
