import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { archiveConversation } from "@/hooks/useConversations";
import type * as ConversationsModule from "@/hooks/useConversations";
import { useHostFilesystem } from "@/hooks/useHostFilesystem";
import { type Host, useHostModelOptions, useHosts } from "@/hooks/useHosts";
import { MainSessionError, useChooseMainSession, useMainSession } from "@/hooks/useMainSession";
import type * as MainSessionModule from "@/hooks/useMainSession";
import { useSandboxModelOptions } from "@/hooks/useSandboxModelOptions";
import type * as SandboxModelOptionsModule from "@/hooks/useSandboxModelOptions";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import type * as RoutingModule from "@/lib/routing";
import { createSession } from "@/lib/sessionsApi";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import { testAgent } from "@/test/agentFixtures";

import { MainSessionPage } from "./MainSessionPage";

vi.mock("@/hooks/useHosts", () => ({ useHosts: vi.fn(), useHostModelOptions: vi.fn() }));
vi.mock("@/hooks/useAvailableAgents", () => ({ useAvailableAgents: vi.fn() }));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof ConversationsModule>()),
  archiveConversation: vi.fn(),
}));
vi.mock("@/hooks/useHostFilesystem", () => ({ useHostFilesystem: vi.fn() }));
vi.mock("@/hooks/useSandboxModelOptions", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxModelOptionsModule>()),
  useSandboxModelOptions: vi.fn(),
}));
vi.mock("@/hooks/useMainSession", async (importOriginal) => ({
  ...(await importOriginal<typeof MainSessionModule>()),
  useMainSession: vi.fn(),
  useChooseMainSession: vi.fn(),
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

const CLAUDE_CODE = testAgent("ag_claude_native", "claude-native-ui", {
  display_name: "Claude Code",
  harness: "claude-native",
});
const CODEX = testAgent("ag_codex_native", "codex-native-ui", {
  display_name: "Codex",
  harness: "codex-native",
});
const chooseMainSession = vi.fn();

function setMainSession(sessionId: string | null) {
  vi.mocked(useMainSession).mockReturnValue({
    available: true,
    state: { session_id: sessionId },
    query: { isError: false },
  } as unknown as ReturnType<typeof useMainSession>);
}

function setHostModels(ids: string[]) {
  vi.mocked(useHostModelOptions).mockReturnValue({
    data: ids.map((id) => ({ id, displayName: id, isDefault: id === "sonnet" })),
    isLoading: false,
  } as unknown as ReturnType<typeof useHostModelOptions>);
}

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
        <TooltipProvider>
          <MemoryRouter>
            <MainSessionPage />
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

describe("MainSessionPage", () => {
  beforeEach(() => {
    localStorage.clear();
    navigate.mockClear();
    chooseMainSession.mockReset();
    vi.mocked(createSession).mockReset();
    vi.mocked(archiveConversation)
      .mockReset()
      .mockResolvedValue({} as never);
    vi.mocked(useChooseMainSession).mockReturnValue({
      mutateAsync: chooseMainSession,
    } as unknown as ReturnType<typeof useChooseMainSession>);
    vi.mocked(useHosts).mockReturnValue({
      data: [{ host_id: "host_1", name: "laptop", owner: "you", status: "online" } as Host],
    } as ReturnType<typeof useHosts>);
    localStorage.setItem("omnigent:recent-workspaces", JSON.stringify({ host_1: ["/srv/app"] }));
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [CODEX, CLAUDE_CODE],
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
    vi.mocked(createSession).mockResolvedValue({ id: "conv_main" } as Awaited<
      ReturnType<typeof createSession>
    >);
  });
  afterEach(cleanup);

  it("opens the Main session the viewer already has", async () => {
    setMainSession("conv_existing");
    renderPage();

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith("/c/conv_existing", { replace: true }),
    );
    expect(screen.queryByTestId("main-session-setup")).toBeNull();
  });

  it("starts native Claude Code on Opus, whatever the new-session page used last", async () => {
    setMainSession(null);
    setHostModels(["sonnet", "opus"]);
    // The new-session page last started Codex; Main has its own defaults.
    localStorage.setItem("omnigent:last-agent-id", CODEX.id);
    chooseMainSession.mockResolvedValue({ session_id: "conv_main" });
    renderPage();

    expect(screen.getByTestId("main-session-agent")).toHaveTextContent("Claude Code");
    fireEvent.click(screen.getByTestId("main-session-start"));

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_main"));
    const [agentId, , options] = vi.mocked(createSession).mock.calls[0]!;
    expect(agentId).toBe(CLAUDE_CODE.id);
    expect(options).toMatchObject({
      title: "Main",
      hostId: "host_1",
      workspace: "/srv/app",
      modelOverride: "opus",
    });
    expect(chooseMainSession).toHaveBeenCalledWith("conv_main");
  });

  it("keeps the host's default model where the host doesn't offer Opus", async () => {
    setMainSession(null);
    setHostModels(["sonnet"]);
    chooseMainSession.mockResolvedValue({ session_id: "conv_main" });
    renderPage();

    fireEvent.click(screen.getByTestId("main-session-start"));

    await waitFor(() => expect(navigate).toHaveBeenCalledWith("/c/conv_main"));
    expect(vi.mocked(createSession).mock.calls[0]![2]?.modelOverride).toBeUndefined();
  });

  it("archives the new session when another tab made a Main session first", async () => {
    setMainSession(null);
    chooseMainSession.mockRejectedValue(new MainSessionError("You already have one", 409));
    renderPage();

    fireEvent.click(screen.getByTestId("main-session-start"));

    await waitFor(() => expect(archiveConversation).toHaveBeenCalledWith("conv_main", true));
    expect(navigate).not.toHaveBeenCalled();
    expect(screen.queryByTestId("main-session-error")).toBeNull();
  });

  it("shows why a start failed and keeps the setup open", async () => {
    setMainSession(null);
    vi.mocked(createSession).mockRejectedValue(new Error("The host went offline"));
    renderPage();

    fireEvent.click(screen.getByTestId("main-session-start"));

    expect(await screen.findByTestId("main-session-error")).toHaveTextContent(
      "The host went offline",
    );
    expect(chooseMainSession).not.toHaveBeenCalled();
    expect(screen.getByTestId("main-session-start")).toBeEnabled();
  });
});
