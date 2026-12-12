// Warm session switches: a sidebar-style click switches the store with the navigation,
// so the commit landing `/c/:id` skips the hydrating placeholder and the surface stays mounted.
import { forwardRef, Profiler, useContext, useLayoutEffect } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  BrowserRouter,
  MemoryRouter,
  Outlet,
  Route,
  Routes,
  useLocation,
  useParams,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { getBasePath, withBasePath } from "@/lib/basePath";
import {
  basenamedRouting,
  Link,
  reactRouterRouting,
  RoutingProvider,
  useRebasePath,
  type OmnigentLinkProps,
  type RoutingApi,
} from "@/lib/routing";
import { TooltipProvider } from "@/components/ui/tooltip";
import type * as HeaderConversationMenuModule from "@/shell/HeaderConversationMenu";
import { AppShell } from "@/shell/AppShell";
import { useCommandContext } from "@/shell/commandContext";
import { SubagentPanelOpenerContext } from "@/shell/subagentPanelOpener";
import { writeWorkspacePanelDefault } from "@/lib/workspacePanelPreferences";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { Sidebar } from "@/shell/Sidebar";
import { conversation } from "@/test/sidebarMockHelpers";
import { sessionRowsPage } from "@/lib/sidebarData";
import type { UserMessageBlock } from "@/lib/blocks";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import * as capabilities from "@/lib/capabilities";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { switchSessionBeforeNavigate, isWarmSwitchPending } from "@/lib/warmSessionSwitch";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { useSessionNumberHotkeys } from "@/hooks/useSessionNumberHotkeys";
import { skillsQueryKey } from "@/hooks/useSkills";
import { childSessionsQueryKey, type ChildSessionInfo } from "@/hooks/useChildSessions";
import { conversationRegistry } from "@/store/conversationRegistry";
import {
  consumePendingInitialPrompt,
  initChatStore,
  setPendingInitialPrompt,
  useChatStore,
} from "@/store/chatStore";
import { clearSessionDrafts, getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import * as clipboard from "@/lib/clipboard";
import * as serverOrigin from "@/lib/serverOrigin";
import * as alwaysSteer from "@/lib/alwaysSteerPreferences";
import { resetStreamSlotManager } from "@/store/streamSlots";
import * as sessionsApi from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import type * as NativeBridgeModule from "@/lib/nativeBridge";
import { acceptLaunchOffer, routeOpenedPath } from "@/shell/floatingComposer/floatingLaunch";
import { setSplitOnScreen } from "@/shell/chatPaneToolbarHost";
import { ChatPage } from "./ChatPage";

// The desktop shell's floating-panel bridge, present only in the launch hand-off test.
const launchShell = vi.hoisted(() => ({
  current: undefined as
    | {
        takeLaunchOffer: ReturnType<typeof vi.fn>;
        confirmLaunchOffer: ReturnType<typeof vi.fn>;
        declineLaunchOffer: ReturnType<typeof vi.fn>;
      }
    | undefined,
}));
vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<typeof NativeBridgeModule>()),
  floatingComposerBridge: () => launchShell.current,
}));

// Observe the committed menu destination without replacing its real actions.
vi.mock("@/shell/HeaderConversationMenu", async (importOriginal) => {
  const original = await importOriginal<typeof HeaderConversationMenuModule>();
  return {
    ...original,
    HeaderConversationMenu: (props: Parameters<typeof original.HeaderConversationMenu>[0]) => (
      <span data-header-menu-target={props.conversation.id}>
        <original.HeaderConversationMenu {...props} />
      </span>
    ),
  };
});

const initialStoreState = useChatStore.getState();

/** A committed user turn, so each conversation's transcript has visible text. */
function userBlock(id: string, text: string): UserMessageBlock {
  return {
    type: "user_message",
    ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: id, itemId: id },
    content: [{ type: "input_text", text }],
  };
}

/** A retained entry with an open stream — what a warm switch paints from. */
function seedLiveEntry(id: string, text: string) {
  const entry = conversationRegistry.acquire(id);
  entry.setState({
    abortController: new AbortController(),
    blocks: [userBlock(id, text)],
    boundAgentId: "agent_example",
  });
  return entry;
}

/** The chat surface's scroll container; a remount replaces the DOM node. */
const transcriptNode = () => document.querySelector(".session-chat-transcript");

interface CommitShape {
  urlConvId: string | undefined;
  search: string;
  activeConversationId: string | null;
  loadingConversation: boolean;
  commandConversationId?: string;
}
const commitLog: CommitShape[] = [];

/** Records what each commit of the route saw, so placeholder commits are observable. */
function RouteCommitLog() {
  const { conversationId: urlConvId } = useParams<{ conversationId: string }>();
  const { search } = useLocation();
  const activeConversationId = useChatStore((s) => s.conversationId);
  const loadingConversation = useChatStore((s) => s.loadingConversation);
  const command = useCommandContext();
  useLayoutEffect(() => {
    commitLog.push({
      urlConvId,
      search,
      activeConversationId,
      loadingConversation,
      commandConversationId: command.session?.id,
    });
  });
  return null;
}

/** The sidebar row's click shape: switch first, then let the Link navigate. */
function SessionLink({
  id,
  label,
  deferNavigation = false,
  search = "",
}: {
  id: string;
  label: string;
  deferNavigation?: boolean;
  search?: string;
}) {
  const rebasePath = useRebasePath();
  return (
    <Link
      to={`/c/${id}${search}`}
      onClick={(event) => {
        switchSessionBeforeNavigate(id, rebasePath);
        if (deferNavigation) {
          event.preventDefault();
          window.history.pushState({}, "", withBasePath(rebasePath(`/c/${id}${search}`)));
        }
      }}
    >
      {label}
    </Link>
  );
}

/** The sidebar's ⌘1…⌘9 keys, over the sessions the test seeds, as a Mac reports them. */
function SessionNumberKeys() {
  useSessionNumberHotkeys(["conv_a", "conv_b", "conv_c"], true);
  return null;
}

function SubagentRevealProbe() {
  const open = useContext(SubagentPanelOpenerContext);
  return (
    <button type="button" onClick={() => open?.("conv_worker")}>
      reveal subagent
    </button>
  );
}

const CancelingHostLink = forwardRef<HTMLAnchorElement, OmnigentLinkProps>(
  function CancelingHostLink({ onClick, ...props }, ref) {
    const BaseLink = reactRouterRouting.Link;
    return (
      <BaseLink
        {...props}
        ref={ref}
        onClick={(event) => {
          onClick?.(event);
          event.preventDefault();
        }}
      />
    );
  },
);

function renderPage(
  qc = new QueryClient(),
  options: {
    betaSearch?: string;
    deferNavigation?: boolean;
    initialConversationId?: string;
    initialSearch?: string;
    info?: Partial<capabilities.ServerInfo>;
    routing?: RoutingApi;
    sidebar?: boolean;
    shell?: boolean;
    revealProbe?: boolean;
    numberKeys?: boolean;
    onCommit?: () => void;
  } = {},
) {
  const info = { ...FALLBACK_SERVER_INFO, ...options.info };
  const routing = options.routing ?? reactRouterRouting;
  const initialPath =
    withBasePath(routing.rebasePath(`/c/${options.initialConversationId ?? "conv_a"}`)) +
    (options.initialSearch ?? "");
  window.history.replaceState({}, "", initialPath);
  const Router = options.deferNavigation ? MemoryRouter : BrowserRouter;
  vi.spyOn(capabilities, "getCachedServerInfo").mockReturnValue(info);
  render(
    <QueryClientProvider client={qc}>
      <CapabilitiesProvider info={info}>
        <SidebarDataProvider>
          <Router initialEntries={[initialPath]} basename={getBasePath() || undefined}>
            <RoutingProvider value={routing}>
              <Routes>
                <Route
                  element={
                    options.shell ? (
                      <Profiler id="shell" onRender={options.onCommit ?? (() => {})}>
                        <TooltipProvider>
                          <AppShell />
                        </TooltipProvider>
                      </Profiler>
                    ) : (
                      <Outlet />
                    )
                  }
                >
                  <Route
                    path={routing.rebasePath("/c/:conversationId")}
                    element={
                      <>
                        <RouteCommitLog />
                        {options.revealProbe && <SubagentRevealProbe />}
                        {options.numberKeys && <SessionNumberKeys />}
                        {options.sidebar && (
                          <TooltipProvider>
                            <Sidebar open onClose={() => {}} />
                          </TooltipProvider>
                        )}
                        <SessionLink
                          id="conv_a"
                          label="open alpha"
                          deferNavigation={options.deferNavigation}
                        />
                        <SessionLink
                          id="conv_b"
                          label="open beta"
                          deferNavigation={options.deferNavigation}
                          search={options.betaSearch}
                        />
                        <SessionLink
                          id="conv_c"
                          label="open gamma"
                          deferNavigation={options.deferNavigation}
                        />
                        <Link to="/c/conv_a">finish alpha navigation</Link>
                        <Link to={`/c/conv_b${options.betaSearch ?? ""}`}>
                          finish beta navigation
                        </Link>
                        <Link to="/c/conv_c">finish gamma navigation</Link>
                        <ChatPage />
                      </>
                    }
                  />
                </Route>
              </Routes>
            </RoutingProvider>
          </Router>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

function renderWarmComposer(
  options: {
    session?: Partial<Session>;
    deferNavigation?: boolean;
    info?: Partial<capabilities.ServerInfo>;
    routing?: RoutingApi;
    sidebar?: boolean;
  } = {},
) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  initChatStore(qc);
  for (const id of ["conv_a", "conv_b"]) {
    seedLiveEntry(id, id === "conv_a" ? "alpha transcript" : "beta transcript").setState({
      sessionHarness: options.session?.harness ?? null,
    });
    qc.setQueryData(["session", id], {
      id,
      agentId: "agent_example",
      permissionLevel: 4,
      status: "idle",
      labels: {},
      ...options.session,
    });
  }
  useChatStore.setState({ boundAgentId: "agent_example" });
  renderPage(qc, {
    deferNavigation: options.deferNavigation,
    info: options.info,
    routing: options.routing,
    sidebar: options.sidebar,
  });
}

function headerSnapshot() {
  const breadcrumb = document.querySelector(".conversation-breadcrumb");
  const title = breadcrumb?.querySelector('[data-testid="header-title"], .breadcrumb-parent-link');
  const project = breadcrumb?.querySelector('[aria-label^="Project: "]');
  const rail = document.querySelector<HTMLElement>('aside[aria-label="Workspace"]');
  return {
    ...commitLog.at(-1),
    title: title?.textContent ?? null,
    project: project?.getAttribute("aria-label") ?? null,
    icon: project?.textContent ?? null,
    parentLink: breadcrumb?.querySelector(".breadcrumb-parent-link")?.getAttribute("href") ?? null,
    breadcrumb: breadcrumb?.textContent ?? null,
    menuTarget:
      breadcrumb
        ?.querySelector("[data-header-menu-target]")
        ?.getAttribute("data-header-menu-target") ?? null,
    transcript: transcriptNode()?.textContent ?? "",
    railState: rail?.getAttribute("data-state") ?? null,
    railWidth: rail?.style.getPropertyValue("--omnigent-reserved-width") ?? null,
    railResizeDisabled:
      rail?.querySelector('[aria-label="Resize panel"]')?.getAttribute("aria-disabled") ?? null,
  };
}

function stubSidebarFetch(
  rows: ReturnType<typeof sessionRowsPage>,
  projects: { id: string; name: string; icon: string }[] = [],
) {
  vi.stubGlobal(
    "fetch",
    vi.fn((url: string) => {
      if (String(url).includes("/projects"))
        return Promise.resolve(new Response(JSON.stringify(projects)));
      if (String(url).includes("/v1/sessions?"))
        return Promise.resolve(new Response(JSON.stringify(rows)));
      return new Promise<Response>(() => {});
    }),
  );
}

function renderHeaderPage(
  child: boolean,
  frames: ReturnType<typeof headerSnapshot>[],
  deferNavigation = true,
  initialSearch?: string,
  configureQueries?: (client: QueryClient) => void,
  betaSearch?: string,
  revealProbe = false,
  info?: Partial<capabilities.ServerInfo>,
) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  initChatStore(qc);
  seedLiveEntry("conv_a", "alpha transcript");
  seedLiveEntry("conv_b", "beta transcript");
  const rows = sessionRowsPage([
    conversation("conv_a", {
      title: "Alpha session",
      permission_level: 4,
      project_id: "project_a",
    }),
    conversation(child ? "conv_parent" : "conv_b", {
      title: child ? "Beta parent" : "Beta session",
      permission_level: 4,
      project_id: "project_b",
    }),
  ]);
  const projects = [
    { id: "project_a", name: "Alpha project", icon: "X" },
    { id: "project_b", name: "Beta project", icon: "Y" },
  ];
  qc.setQueryData(["projects"], projects);
  for (const id of ["conv_a", "conv_b", "conv_parent"]) {
    qc.setQueryData(["session", id], {
      id,
      agentId: `agent_${id}`,
      agentName: "Example agent",
      permissionLevel: 4,
      status: "idle",
      title: id === "conv_a" ? "Alpha session" : "Beta session",
      createdAt: 0,
      labels: {},
      items: [],
      pendingElicitations: [],
      parentSessionId: id === "conv_b" && child ? "conv_parent" : null,
      subAgentName: id === "conv_b" && child ? "Worker B" : null,
    });
    qc.setQueryData(["session-agent", id], {
      id: `agent_${id}`,
      name: "Example agent",
      mcp_servers: [],
      policies: [],
      terminals: [],
    });
  }
  configureQueries?.(qc);
  useChatStore.setState({ boundAgentId: "agent_conv_a" });
  writeWorkspacePanelDefault("collapsed");
  stubSidebarFetch(rows, projects);
  renderPage(qc, {
    shell: true,
    deferNavigation,
    initialSearch,
    betaSearch,
    revealProbe,
    info,
    onCommit: () => frames.push(headerSnapshot()),
  });
  return qc;
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  window.history.replaceState({}, "", "/c/conv_a");
  useChatStore.setState({
    conversationId: "conv_a",
    blocks: [userBlock("item_a", "alpha transcript")],
    loadingConversation: false,
    conversationLoadError: null,
  });
});

afterEach(() => {
  cleanup();
  window.history.replaceState({}, "", "/");
  window.getSelection()?.removeAllRanges();
  useChatStore.getState().abortController?.abort();
  conversationRegistry.clear();
  clearSessionDrafts();
  localStorage.clear();
  sessionStorage.clear();
  consumePendingInitialPrompt("conv_a");
  consumePendingInitialPrompt("conv_c");
  launchShell.current = undefined;
  useChatStore.setState(initialStoreState);
  commitLog.length = 0;
  if (vi.isFakeTimers()) vi.clearAllTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("ChatPage warm switch", () => {
  it.each([
    ["claude-native", "claude-code-native-ui", "/example-skill check"],
    ["codex-native", "codex-native-ui", "$example-skill check"],
  ])(
    "dispatches skills for the visible %s or SDK session before the route commits",
    async (harness, wrapper, command) => {
      const qc = renderHeaderPage(false, []);
      act(() => {
        for (const id of ["conv_a", "conv_b"]) {
          const session = {
            ...qc.getQueryData<Session>(["session", id])!,
            harness: id === "conv_b" ? harness : "claude-sdk",
            labels: id === "conv_b" ? { "omnigent.wrapper": wrapper } : {},
            hostId: "host_example",
            workspace: "/workspace/example",
          };
          qc.setQueryData(["session", id], session);
          qc.setQueryData(
            skillsQueryKey({
              sessionId: id,
              scope: {
                hostId: session.hostId,
                harness: session.harness,
                workspace: session.workspace,
                agentId: session.agentId,
                subAgentName: session.subAgentName,
              },
            }),
            { skills: [{ name: "example-skill", description: "Example skill" }], warnings: [] },
          );
          conversationRegistry.peek(id)!.setState({ sessionHarness: session.harness });
        }
      });
      const send = vi.fn().mockResolvedValue(undefined);
      const sendSlashCommand = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ send, sendSlashCommand });
      await screen.findByText("alpha transcript");
      const surface = transcriptNode();

      fireEvent.click(screen.getByRole("link", { name: "open beta" }));
      expect(headerSnapshot()).toMatchObject({
        urlConvId: "conv_a",
        activeConversationId: "conv_b",
      });
      expect(transcriptNode()).toBe(surface);
      const nativeInput = screen.getByRole("textbox");
      fireEvent.change(nativeInput, { target: { value: command } });
      fireEvent.keyDown(nativeInput, { key: "Enter" });
      expect(send).toHaveBeenCalledWith(
        command,
        expect.any(String),
        undefined,
        expect.objectContaining({ pinnedConversationId: "conv_b" }),
      );
      expect(sendSlashCommand).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
      fireEvent.click(screen.getByRole("link", { name: "open alpha" }));
      expect(headerSnapshot()).toMatchObject({
        urlConvId: "conv_b",
        activeConversationId: "conv_a",
      });
      expect(transcriptNode()).toBe(surface);
      send.mockClear();
      const sdkInput = screen.getByRole("textbox");
      fireEvent.change(sdkInput, { target: { value: "/example-skill check" } });
      fireEvent.keyDown(sdkInput, { key: "Enter" });
      expect(sendSlashCommand).toHaveBeenCalledWith(
        "example-skill",
        "check",
        expect.any(String),
        expect.objectContaining({ pinnedConversationId: "conv_a" }),
      );
      expect(send).not.toHaveBeenCalled();
    },
  );

  it("live target: the surface stays mounted and no placeholder renders", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedLiveEntry("conv_a", "alpha transcript");
    seedLiveEntry("conv_b", "beta transcript");
    renderPage(qc);
    await waitFor(() => expect(document.body.textContent).toContain("alpha transcript"));
    const surfaceBefore = transcriptNode();
    expect(surfaceBefore).not.toBeNull();
    commitLog.length = 0;

    act(() => fireEvent.click(screen.getByRole("link", { name: "open beta" })));

    expect(useChatStore.getState().conversationId).toBe("conv_b");
    expect(screen.queryByText("Loading conversation…")).toBeNull();
    expect(transcriptNode()).toBe(surfaceBefore);
    await waitFor(() => expect(document.body.textContent).toContain("beta transcript"));
    // The store write re-renders one frame before the URL's transition commit
    // (external-store updates are synchronous); the gate holds the surface
    // through that window, so every commit after the click shows the target.
    expect(commitLog.every((commit) => commit.activeConversationId === "conv_b")).toBe(true);
    expect(commitLog).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ urlConvId: "conv_b", activeConversationId: "conv_b" }),
      ]),
    );
  });

  it.each([false, true])(
    "uses the host routing prefix for the real sidebar and chat (canceled: %s)",
    async (canceled) => {
      const basename = "/ml/omnigent-embed";
      const rows = sessionRowsPage([conversation("conv_a"), conversation("conv_b")]);
      stubSidebarFetch(rows);
      const routing = basenamedRouting(
        basename,
        canceled ? { ...reactRouterRouting, Link: CancelingHostLink } : reactRouterRouting,
      );
      renderWarmComposer({ routing, sidebar: true });
      const row = await screen.findByText("conv_b");
      await screen.findByText("alpha transcript");
      const surface = transcriptNode();
      const switchTo = vi.spyOn(useChatStore.getState(), "switchTo");
      vi.useFakeTimers();

      fireEvent.click(row);
      expect(useChatStore.getState().conversationId).toBe("conv_b");
      if (!canceled) {
        expect(screen.getByText("beta transcript")).toBeInTheDocument();
        expect(screen.queryByText("Loading conversation…")).toBeNull();
        expect(transcriptNode()).toBe(surface);
      }
      await act(() => vi.advanceTimersByTimeAsync(0));

      const target = canceled ? "conv_a" : "conv_b";
      expect(useChatStore.getState().conversationId).toBe(target);
      expect(window.location.pathname).toBe(`${basename}/c/${target}`);
      expect(commitLog.at(-1)).toMatchObject({ urlConvId: target, activeConversationId: target });
      expect(screen.queryByText("Loading conversation…")).toBeNull();
      if (canceled) expect(screen.getByText("alpha transcript")).toBeInTheDocument();
      else {
        expect(transcriptNode()).toBe(surface);
        expect(switchTo.mock.calls).not.toContainEqual(["conv_a"]);
      }
    },
  );

  it.each([false, true])(
    "updates the header with the transcript in one pending commit (child: %s)",
    async (child) => {
      const frames: ReturnType<typeof headerSnapshot>[] = [];
      renderHeaderPage(child, frames);
      await screen.findByRole("button", { name: "Project: Alpha project" });
      await screen.findByText("alpha transcript");
      frames.length = 0;

      fireEvent.click(screen.getByRole("link", { name: "open beta" }));

      const expected = child ? "Beta parent" : "Beta session";
      const pending = frames.filter(
        (frame) => frame.urlConvId === "conv_a" && frame.activeConversationId === "conv_b",
      );
      expect(pending.length).toBeGreaterThan(0);
      for (const frame of pending) {
        expect(frame.transcript).toContain("beta transcript");
        expect(frame.title).toBe(expected);
        expect(frame.project).toBe("Project: Beta project");
        expect(frame.icon).toContain("Y");
        expect(frame.menuTarget).toBe(child ? null : "conv_b");
        expect(frame.parentLink).toBe(child ? "/c/conv_parent" : null);
        expect(frame.commandConversationId).toBe("conv_a");
        if (child) expect(frame.breadcrumb).toContain("Worker B");
      }
      fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
      expect(headerSnapshot()).toMatchObject({
        title: expected,
        project: "Project: Beta project",
        menuTarget: child ? null : "conv_b",
        parentLink: child ? "/c/conv_parent" : null,
        urlConvId: "conv_b",
        activeConversationId: "conv_b",
        commandConversationId: "conv_b",
      });
      expect(
        frames.filter(
          (frame) => frame.transcript.includes("beta transcript") && frame.title !== expected,
        ),
      ).toEqual([]);
    },
  );

  it.each([
    [true, false, false],
    [false, true, false],
    [false, true, true],
  ])(
    "updates the rail with the transcript in a pending warm commit (%s to %s, child: %s)",
    async (from, to, child) => {
      vi.stubGlobal("innerWidth", 1800);
      writeSessionWorkspaceState("conv_a", { open: from, widthPx: 320 });
      writeSessionWorkspaceState("conv_b", { open: to, widthPx: child ? 360 : 420 });
      if (child) writeSessionWorkspaceState("conv_parent", { widthPx: 420 });
      const frames: ReturnType<typeof headerSnapshot>[] = [];
      renderHeaderPage(child, frames);
      await screen.findByText("alpha transcript");
      await waitFor(() => expect(headerSnapshot().railState).toBe(from ? "open" : "closed"));
      frames.length = 0;

      fireEvent.click(screen.getByRole("link", { name: "open beta" }));

      const pending = frames.filter(
        (frame) => frame.urlConvId === "conv_a" && frame.activeConversationId === "conv_b",
      );
      expect(pending.length).toBeGreaterThan(0);
      for (const frame of pending) {
        expect(frame.transcript).toContain("beta transcript");
        expect(frame.railState).toBe(to ? "open" : "closed");
        expect(frame.railWidth).toBe("420px");
      }
      expect(panelMaskSnapshot().masked).toBe(to);
      expect(screen.queryByText("Loading workspace…") !== null).toBe(to);
      fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
      expect(headerSnapshot()).toMatchObject({
        urlConvId: "conv_b",
        railState: to ? "open" : "closed",
        railWidth: "420px",
      });
    },
  );

  it.each([false, true])(
    "keeps the same fallback width through router catch-up when the target snapshot is missing (cached tree: %s)",
    async (cachedTree) => {
      vi.stubGlobal("innerWidth", 1800);
      writeSessionWorkspaceState("conv_a", { open: true, widthPx: 320 });
      writeSessionWorkspaceState("conv_b", { open: true, widthPx: 420 });
      const frames: ReturnType<typeof headerSnapshot>[] = [];
      renderHeaderPage(true, frames, true, undefined, (client) => {
        client.removeQueries({ queryKey: ["session", "conv_b"], exact: true });
        if (cachedTree) {
          client.setQueryData<ChildSessionInfo[]>(childSessionsQueryKey("conv_a"), [
            {
              id: "conv_b",
              title: null,
              task_summary: null,
              tool: null,
              session_name: null,
              current_task_status: null,
              busy: false,
              last_message_preview: null,
              pending_elicitations_count: 0,
            },
          ]);
        }
      });
      await screen.findByText("alpha transcript");
      frames.length = 0;

      fireEvent.click(screen.getByRole("link", { name: "open beta" }));
      const expectedWidth = cachedTree ? "320px" : "420px";
      expect(headerSnapshot()).toMatchObject({
        urlConvId: "conv_a",
        activeConversationId: "conv_b",
        railWidth: expectedWidth,
        railResizeDisabled: "true",
      });
      fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
      expect(headerSnapshot()).toMatchObject({ urlConvId: "conv_b", railWidth: expectedWidth });
      expect(frames.filter((frame) => frame.transcript.includes("beta transcript"))).toEqual(
        expect.arrayContaining([expect.objectContaining({ railWidth: expectedWidth })]),
      );
      expect(
        frames
          .filter((frame) => frame.transcript.includes("beta transcript"))
          .every((frame) => frame.railWidth === expectedWidth),
      ).toBe(true);
      if (!cachedTree) expect(headerSnapshot().railResizeDisabled).toBe("true");
      expect(readSessionWorkspaceState("conv_a").widthPx).toBe(320);
      expect(readSessionWorkspaceState("conv_b").widthPx).toBe(420);
    },
  );

  it("keeps the tentative parent width until an uncached root resolves", async () => {
    vi.stubGlobal("innerWidth", 1800);
    writeSessionWorkspaceState("conv_a", { open: true, widthPx: 320 });
    writeSessionWorkspaceState("conv_b", { open: true });
    writeSessionWorkspaceState("conv_parent", { widthPx: 420 });
    writeSessionWorkspaceState("conv_root", { widthPx: 480 });
    const frames: ReturnType<typeof headerSnapshot>[] = [];
    let client: QueryClient | undefined;
    renderHeaderPage(true, frames, true, undefined, (queryClient) => {
      client = queryClient;
      queryClient.removeQueries({ queryKey: ["session", "conv_parent"], exact: true });
    });
    await screen.findByText("alpha transcript");
    frames.length = 0;

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    expect(headerSnapshot()).toMatchObject({ railWidth: "420px", railResizeDisabled: "true" });
    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
    expect(headerSnapshot()).toMatchObject({ railWidth: "420px", railResizeDisabled: "true" });
    expect(
      frames
        .filter((frame) => frame.transcript.includes("beta transcript"))
        .every((frame) => frame.railWidth === "420px"),
    ).toBe(true);
    fireEvent.keyDown(screen.getByRole("separator", { name: "Resize panel" }), {
      key: "ArrowLeft",
    });
    expect(readSessionWorkspaceState("conv_parent").widthPx).toBe(420);

    act(() => client?.setQueryData(["rootSessionId", "conv_b"], "conv_root"));
    await waitFor(() =>
      expect(headerSnapshot()).toMatchObject({ railWidth: "480px", railResizeDisabled: "false" }),
    );
    fireEvent.keyDown(screen.getByRole("separator", { name: "Resize panel" }), {
      key: "ArrowLeft",
    });
    expect(readSessionWorkspaceState("conv_root").widthPx).toBe(500);
    expect(readSessionWorkspaceState("conv_a").widthPx).toBe(320);
    expect(readSessionWorkspaceState("conv_parent").widthPx).toBe(420);
  });

  it("does not apply the outgoing file link to the incoming rail", async () => {
    writeSessionWorkspaceState("conv_a", { open: false });
    writeSessionWorkspaceState("conv_b", { open: false });
    const frames: ReturnType<typeof headerSnapshot>[] = [];
    renderHeaderPage(false, frames, true, "?file=example.txt");
    await screen.findByText("alpha transcript");
    await waitFor(() => expect(headerSnapshot().railState).toBe("open"));
    frames.length = 0;

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    const pending = frames.filter(
      (frame) => frame.urlConvId === "conv_a" && frame.activeConversationId === "conv_b",
    );
    expect(pending.length).toBeGreaterThan(0);
    expect(pending.every((frame) => frame.railState === "closed")).toBe(true);
  });

  it.each(["?file=target.txt&line=3&comment=abc&keep=yes", "?panel=agents&keep=yes"])(
    "removes an incoming workspace link when the pending rail is collapsed (%s)",
    async (search) => {
      writeSessionWorkspaceState("conv_a", { open: false });
      writeSessionWorkspaceState("conv_b", { open: false });
      const frames: ReturnType<typeof headerSnapshot>[] = [];
      renderHeaderPage(false, frames, true, undefined, undefined, search);
      await screen.findByText("alpha transcript");
      fireEvent.click(screen.getByRole("link", { name: "open beta" }));
      expect(headerSnapshot()).toMatchObject({ urlConvId: "conv_a", railState: "open" });

      fireEvent.click(screen.getByRole("button", { name: /collapse right panel/i }));
      expect(headerSnapshot()).toMatchObject({
        urlConvId: "conv_a",
        search: "",
        railState: "closed",
      });
      fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));

      await waitFor(() =>
        expect(headerSnapshot()).toMatchObject({
          urlConvId: "conv_b",
          search: "?keep=yes",
          railState: "closed",
        }),
      );
      expect(readSessionWorkspaceState("conv_b").open).toBe(false);
      expect(
        frames
          .filter((frame) => frame.urlConvId === "conv_b")
          .every((frame) => frame.railState === "closed"),
      ).toBe(true);
    },
  );

  it.each([
    {
      name: "does not clear a newer file link arriving during the pending switch",
      search: "?file=second.txt",
      beforeCollapse: () => window.history.replaceState({}, "", "/c/conv_b?file=first.txt"),
    },
    {
      name: "forgets a pending collapse when the user switches away",
      search: "?file=target.txt",
      afterCollapse: () => {
        fireEvent.click(screen.getByRole("link", { name: "open alpha" }));
        fireEvent.click(screen.getByRole("link", { name: "open beta" }));
      },
    },
    {
      name: "keeps the incoming file link if the panel is reopened before navigation catches up",
      search: "?file=target.txt",
      afterCollapse: () =>
        fireEvent.click(screen.getByRole("button", { name: /expand right panel/i })),
    },
    {
      name: "keeps the rail open when a subagent reveal follows a pending collapse",
      search: "?file=target.txt",
      reveal: true,
      afterCollapse: () => {
        fireEvent.click(screen.getByRole("button", { name: "reveal subagent" }));
        expect(headerSnapshot().railState).toBe("open");
      },
    },
  ])("$name", async ({ search, beforeCollapse, afterCollapse, reveal = false }) => {
    writeSessionWorkspaceState("conv_a", { open: false });
    writeSessionWorkspaceState("conv_b", { open: false });
    renderHeaderPage(false, [], true, undefined, undefined, search, reveal);
    await screen.findByText("alpha transcript");
    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    beforeCollapse?.();
    fireEvent.click(screen.getByRole("button", { name: /collapse right panel/i }));
    afterCollapse?.();
    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));

    expect(headerSnapshot()).toMatchObject({ urlConvId: "conv_b", search, railState: "open" });
    if (reveal) expect(readSessionWorkspaceState("conv_b").open).toBe(true);
  });

  it("persists a rail toggle to the incoming session while navigation is pending", async () => {
    writeSessionWorkspaceState("conv_a", { open: true, selectedFilePath: "source.txt" });
    writeSessionWorkspaceState("conv_b", { open: false });
    const frames: ReturnType<typeof headerSnapshot>[] = [];
    renderHeaderPage(false, frames, true, "?filter=source");
    await screen.findByText("alpha transcript");
    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    expect(headerSnapshot().railState).toBe("closed");

    fireEvent.click(screen.getByRole("button", { name: /expand right panel/i }));

    expect(window.location.pathname).toBe("/c/conv_b");
    const sourceCommits = frames.filter((frame) => frame.urlConvId === "conv_a");
    expect(sourceCommits.length).toBeGreaterThan(0);
    expect(sourceCommits.every((frame) => frame.search === "?filter=source")).toBe(true);
    expect(readSessionWorkspaceState("conv_a").open).toBe(true);
    expect(readSessionWorkspaceState("conv_b").open).toBe(true);
    expect(headerSnapshot().railState).toBe("open");
    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
    expect(headerSnapshot().railState).toBe("open");
  });

  it.each(["share", "fork"] as const)(
    "pins the pending header's %s dialog to B",
    async (action) => {
      vi.spyOn(serverOrigin, "isCurrentServerLocal").mockReturnValue(false);
      const copy = vi.spyOn(clipboard, "copyText").mockResolvedValue(undefined);
      const frames: ReturnType<typeof headerSnapshot>[] = [];
      renderHeaderPage(false, frames);
      await screen.findByRole("button", { name: "Project: Alpha project" });
      fireEvent.click(screen.getByRole("link", { name: "open beta" }));

      if (action === "share") {
        fireEvent.click(screen.getByRole("button", { name: "Share session" }));
        await screen.findByRole("dialog", { name: "Share this session" });
        fireEvent.click(screen.getByRole("button", { name: "Copy link" }));
        await waitFor(() =>
          expect(copy).toHaveBeenCalledWith(expect.stringContaining("/c/conv_b")),
        );
      } else {
        fireEvent.keyDown(screen.getByTestId("header-conversation-actions"), { key: "ArrowDown" });
        fireEvent.click(screen.getByTestId("header-fork-conversation"));
        await screen.findByTestId("fork-session-dialog");
        fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));
        expect(await screen.findByPlaceholderText("Fork of Beta session")).toBeInTheDocument();
      }
      fireEvent.click(screen.getByText("finish beta navigation"));
      expect(headerSnapshot().urlConvId).toBe("conv_b");
      if (action === "share")
        expect(screen.getByRole("dialog", { name: "Share this session" })).toBeInTheDocument();
      else expect(screen.getByPlaceholderText("Fork of Beta session")).toBeInTheDocument();
    },
  );

  it("keeps header navigation URL-owned and the placeholder boundary on Back and Forward", async () => {
    const frames: ReturnType<typeof headerSnapshot>[] = [];
    renderHeaderPage(false, frames, false);
    await screen.findByRole("button", { name: "Project: Alpha project" });
    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    expect(headerSnapshot().title).toBe("Beta session");
    const betaSurface = transcriptNode();
    commitLog.length = 0;

    act(() => window.history.back());
    await waitFor(() => expect(useChatStore.getState().conversationId).toBe("conv_a"));
    expect(headerSnapshot()).toMatchObject({
      title: "Alpha session",
      menuTarget: "conv_a",
      urlConvId: "conv_a",
    });
    expect(commitLog).toContainEqual(
      expect.objectContaining({ urlConvId: "conv_a", activeConversationId: "conv_b" }),
    );
    expect(transcriptNode()).not.toBe(betaSurface);
    const alphaSurface = transcriptNode();
    commitLog.length = 0;

    act(() => window.history.forward());
    await waitFor(() => expect(useChatStore.getState().conversationId).toBe("conv_b"));
    expect(headerSnapshot()).toMatchObject({
      title: "Beta session",
      menuTarget: "conv_b",
      urlConvId: "conv_b",
    });
    expect(commitLog).toContainEqual(
      expect.objectContaining({ urlConvId: "conv_b", activeConversationId: "conv_a" }),
    );
    expect(transcriptNode()).not.toBe(alphaSurface);
  });

  it("a session's number key keeps the surface mounted for a live target, as a click does", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedLiveEntry("conv_a", "alpha transcript");
    seedLiveEntry("conv_b", "beta transcript");
    renderPage(qc, { numberKeys: true });
    await waitFor(() => expect(document.body.textContent).toContain("alpha transcript"));
    const surfaceBefore = transcriptNode();
    commitLog.length = 0;

    // A browser's chord for the second session: ⌘⌥2, matched by its key code.
    act(() => {
      fireEvent.keyDown(window, { key: "2", code: "Digit2", metaKey: true, altKey: true });
    });

    expect(window.location.pathname).toBe("/c/conv_b");
    expect(useChatStore.getState().conversationId).toBe("conv_b");
    expect(screen.queryByText("Loading conversation…")).toBeNull();
    expect(transcriptNode()).toBe(surfaceBefore);
    await waitFor(() => expect(document.body.textContent).toContain("beta transcript"));
    expect(commitLog.every((commit) => commit.activeConversationId === "conv_b")).toBe(true);
  });

  it("cold target still shows the placeholder", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedLiveEntry("conv_a", "alpha transcript");
    // conv_c was never opened: no live entry, so the switch must cold-bind and
    // keep the hydrating placeholder until its snapshot lands. The never-settling
    // fetch pins that state for the assertion.
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
    renderPage(qc);
    await waitFor(() => expect(document.body.textContent).toContain("alpha transcript"));
    const surfaceBefore = transcriptNode();

    act(() => fireEvent.click(screen.getByRole("link", { name: "open gamma" })));

    expect(useChatStore.getState().conversationId).toBe("conv_c");
    expect(useChatStore.getState().loadingConversation).toBe(true);
    expect(screen.getByText("Loading conversation…")).toBeInTheDocument();
    expect(transcriptNode()).not.toBe(surfaceBefore);
  });

  it.each([["offer first"], ["route first"], ["URL advanced, router not yet committed"]] as const)(
    "shows a floating-panel launch's prompt and Working until its send (%s)",
    async (ordering) => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      initChatStore(qc);
      seedLiveEntry("conv_a", "alpha transcript");
      // conv_c is the launched session, never opened here; its snapshot never lands, so the
      // page would show the hydrating placeholder for it.
      vi.stubGlobal(
        "fetch",
        vi.fn(() => new Promise<Response>(() => {})),
      );
      const send = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ send });
      renderPage(qc, { deferNavigation: true });
      await screen.findByText("alpha transcript");
      launchShell.current = {
        takeLaunchOffer: vi
          .fn()
          .mockResolvedValue({ text: "Fix the build", skill: null, files: [] }),
        confirmLaunchOffer: vi.fn().mockResolvedValue(true),
        declineLaunchOffer: vi.fn().mockResolvedValue(true),
      };

      // Offer first: the route waits for the message. Route first: it commits at once and shows
      // the placeholder. URL advanced: the URL moves before the router commits.
      const mutations: MutationRecord[] = [];
      const observer = new MutationObserver((records) => mutations.push(...records));
      observer.observe(document.body, { childList: true, subtree: true });
      const commitRoute = () =>
        fireEvent.click(screen.getByRole("link", { name: "finish gamma navigation" }));
      const promptShownAtRoute: boolean[] = [];
      const routeToSession = vi.fn(() => {
        promptShownAtRoute.push(
          useChatStore.getState().pendingUserMessages.some((p) => p.initialDraft !== undefined),
        );
        window.history.pushState({}, "", "/c/conv_c");
        commitRoute();
      });
      const offer = { offerId: 1, sessionId: "conv_c" };
      if (ordering === "offer first") {
        const offered = acceptLaunchOffer(offer);
        routeOpenedPath("/c/conv_c", routeToSession);
        await act(() => offered);
        expect(promptShownAtRoute).toEqual([true]);
      } else if (ordering === "route first") {
        routeOpenedPath("/c/conv_c", routeToSession);
        expect(screen.getByText("Loading conversation…")).toBeInTheDocument();
        await act(() => acceptLaunchOffer(offer));
        expect(promptShownAtRoute).toEqual([false]);
      } else {
        window.history.pushState({}, "", "/c/conv_c");
        await act(() => acceptLaunchOffer(offer));
      }

      expect(launchShell.current.declineLaunchOffer).not.toHaveBeenCalled();
      expect(launchShell.current.confirmLaunchOffer).toHaveBeenCalledWith(1);
      expect(useChatStore.getState()).toMatchObject({
        conversationId: "conv_c",
        loadingConversation: true,
      });
      expect(screen.queryByText("Loading conversation…")).toBeNull();
      expect(screen.getByText("Fix the build")).toBeInTheDocument();
      expect(screen.getByTestId("working-indicator")).toBeInTheDocument();

      if (ordering === "URL advanced, router not yet committed") commitRoute();
      const placeholderMounted = [...mutations, ...observer.takeRecords()].some((record) =>
        [...record.addedNodes].some((node) => node.textContent?.includes("Loading conversation…")),
      );
      observer.disconnect();
      // Only the route-first order mounts the placeholder; the others never show it.
      expect(placeholderMounted).toBe(ordering === "route first");
      expect(commitLog.at(-1)).toMatchObject({
        urlConvId: "conv_c",
        activeConversationId: "conv_c",
      });
      expect(screen.getByText("Fix the build")).toBeInTheDocument();
      expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
      expect(send).not.toHaveBeenCalled();

      // Once the session loads, the page sends the prompt once, under the bubble showing it.
      act(() =>
        conversationRegistry
          .peek("conv_c")!
          .setState({ loadingConversation: false, boundAgentId: "agent_example" }),
      );
      await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
      const [bubble] = useChatStore.getState().pendingUserMessages;
      expect(send).toHaveBeenCalledWith("Fix the build", "agent_example", [], {
        pinnedConversationId: "conv_c",
        reusePendingTempId: bubble!.tempId,
      });
    },
  );

  it("lets a newer navigation win over a held launch route, and queues its prompt", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedLiveEntry("conv_a", "alpha transcript");
    seedLiveEntry("conv_b", "beta transcript");
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
    const send = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ send });
    renderPage(qc, { deferNavigation: true });
    await screen.findByText("alpha transcript");
    // Hold the confirm open so a navigation can land mid-offer.
    let replyToConfirm: (confirmed: boolean) => void = () => {};
    const shell = {
      takeLaunchOffer: vi.fn().mockResolvedValue({ text: "Fix the build", skill: null, files: [] }),
      confirmLaunchOffer: vi.fn(
        () =>
          new Promise<boolean>((resolve) => {
            replyToConfirm = resolve;
          }),
      ),
      declineLaunchOffer: vi.fn().mockResolvedValue(true),
    };
    launchShell.current = shell;
    const routeToSession = vi.fn(() => {
      window.history.pushState({}, "", "/c/conv_c");
      fireEvent.click(screen.getByRole("link", { name: "finish gamma navigation" }));
    });
    const offered = acceptLaunchOffer({ offerId: 1, sessionId: "conv_c" });
    routeOpenedPath("/c/conv_c", routeToSession);
    await waitFor(() => expect(shell.confirmLaunchOffer).toHaveBeenCalledWith(1));

    // The user opens beta while the offer is still being confirmed.
    window.history.pushState({}, "", "/c/conv_b");
    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
    replyToConfirm(true);
    await act(() => offered);

    expect(routeToSession).not.toHaveBeenCalled();
    expect(window.location.pathname).toBe("/c/conv_b");
    expect(useChatStore.getState().conversationId).toBe("conv_b");
    expect(screen.getByText("beta transcript")).toBeInTheDocument();
    expect(commitLog.some((commit) => commit.urlConvId === "conv_c")).toBe(false);
    expect(screen.queryByText("Fix the build")).toBeNull();
    expect(send).not.toHaveBeenCalled();

    // The prompt waits for conv_c, to be sent when the session next opens.
    cleanup();
    expect(consumePendingInitialPrompt("conv_c")).toMatchObject({ text: "Fix the build" });
  });

  it("keeps a held launch route through a same-path query change", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedLiveEntry("conv_a", "alpha transcript");
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise<Response>(() => {})),
    );
    const send = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ send });
    renderPage(qc, { deferNavigation: true });
    await screen.findByText("alpha transcript");
    // Hold the confirm open so a navigation can land mid-offer.
    let replyToConfirm: (confirmed: boolean) => void = () => {};
    const shell = {
      takeLaunchOffer: vi.fn().mockResolvedValue({ text: "Fix the build", skill: null, files: [] }),
      confirmLaunchOffer: vi.fn(
        () =>
          new Promise<boolean>((resolve) => {
            replyToConfirm = resolve;
          }),
      ),
      declineLaunchOffer: vi.fn().mockResolvedValue(true),
    };
    launchShell.current = shell;
    const routeToSession = vi.fn(() => {
      window.history.pushState({}, "", "/c/conv_c");
      fireEvent.click(screen.getByRole("link", { name: "finish gamma navigation" }));
    });
    const offered = acceptLaunchOffer({ offerId: 1, sessionId: "conv_c" });
    routeOpenedPath("/c/conv_c", routeToSession);
    await waitFor(() => expect(shell.confirmLaunchOffer).toHaveBeenCalledWith(1));

    // Alpha's file view replaces only its query, so the page is still on alpha's own path.
    window.history.replaceState({}, "", "/c/conv_a?file=x");
    replyToConfirm(true);
    await act(() => offered);

    expect(routeToSession).toHaveBeenCalledTimes(1);
    expect(window.location.pathname).toBe("/c/conv_c");
    expect(useChatStore.getState().conversationId).toBe("conv_c");
    expect(commitLog.at(-1)).toMatchObject({ urlConvId: "conv_c", activeConversationId: "conv_c" });
    expect(screen.getByText("Fix the build")).toBeInTheDocument();
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
    expect(send).not.toHaveBeenCalled();

    // Once conv_c loads, its prompt is sent under the shown bubble, and none is left queued.
    act(() =>
      conversationRegistry
        .peek("conv_c")!
        .setState({ loadingConversation: false, boundAgentId: "agent_example" }),
    );
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(consumePendingInitialPrompt("conv_c")).toBeNull();
  });

  it("keeps C mounted through two warm clicks before the router commits", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    seedLiveEntry("conv_a", "alpha transcript");
    seedLiveEntry("conv_b", "beta transcript");
    seedLiveEntry("conv_c", "gamma transcript");
    renderPage(qc, { deferNavigation: true });
    await screen.findByText("alpha transcript");
    const surface = transcriptNode();
    const switchTo = vi.spyOn(useChatStore.getState(), "switchTo");
    vi.useFakeTimers();

    act(() => {
      fireEvent.click(screen.getByRole("link", { name: "open beta" }));
      fireEvent.click(screen.getByRole("link", { name: "open gamma" }));
    });
    await act(() => vi.advanceTimersByTimeAsync(5000));
    act(() => useChatStore.setState({ backgroundTaskCount: 1 }));

    expect(commitLog.at(-1)).toMatchObject({ urlConvId: "conv_a", activeConversationId: "conv_c" });
    expect(useChatStore.getState().conversationId).toBe("conv_c");
    expect(window.location.pathname).toBe("/c/conv_c");
    expect(screen.getByText("gamma transcript")).toBeInTheDocument();
    expect(screen.queryByText("Loading conversation…")).toBeNull();
    expect(transcriptNode()).toBe(surface);
    expect(switchTo.mock.calls).toEqual([["conv_b"], ["conv_c"]]);
    fireEvent.click(screen.getByRole("link", { name: "finish gamma navigation" }));
    expect(commitLog.at(-1)).toMatchObject({ urlConvId: "conv_c", activeConversationId: "conv_c" });
    expect(transcriptNode()).toBe(surface);
  });

  it.each([null, { name: "example-skill", args: "check" }])(
    "holds cold A's initial prompt across a warm switch and pins delivery on return: %o",
    async (skill) => {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      initChatStore(qc);
      const alpha = seedLiveEntry("conv_a", "alpha transcript");
      seedLiveEntry("conv_b", "beta transcript");
      alpha.setState({ loadingConversation: true });
      const send = vi.fn().mockResolvedValue(undefined);
      const sendSlashCommand = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({ send, sendSlashCommand, loadingConversation: true });
      setPendingInitialPrompt("conv_a", { text: "alpha private prompt", skill });
      renderPage(qc);
      expect(screen.getByText("Loading conversation…")).toBeInTheDocument();

      fireEvent.click(screen.getByRole("link", { name: "open beta" }));

      expect(screen.getByText("beta transcript")).toBeInTheDocument();
      expect(send).not.toHaveBeenCalled();
      expect(sendSlashCommand).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("link", { name: "open alpha" }));
      expect(send).not.toHaveBeenCalled();
      expect(sendSlashCommand).not.toHaveBeenCalled();
      act(() => alpha.setState({ loadingConversation: false }));

      await waitFor(() => expect(skill ? sendSlashCommand : send).toHaveBeenCalledTimes(1));
      if (skill) {
        expect(sendSlashCommand).toHaveBeenCalledWith(skill.name, skill.args, "agent_example", {
          pinnedConversationId: "conv_a",
        });
        expect(send).not.toHaveBeenCalled();
      } else {
        expect(send).toHaveBeenCalledWith("alpha private prompt", "agent_example", [], {
          pinnedConversationId: "conv_a",
        });
        expect(sendSlashCommand).not.toHaveBeenCalled();
      }
      fireEvent.click(screen.getByRole("link", { name: "open beta" }));
      fireEvent.click(screen.getByRole("link", { name: "open alpha" }));
      expect(skill ? sendSlashCommand : send).toHaveBeenCalledTimes(1);
    },
  );

  it("pins sends and queues to the visible session during a pending switch and keeps drafts per session", async () => {
    resetStreamSlotManager();
    vi.spyOn(alwaysSteer, "readAlwaysSteer").mockReturnValue(false);
    const send = vi.fn().mockResolvedValue(undefined);
    const enqueue = vi.fn();
    useChatStore.setState({ send, enqueueMessage: enqueue });
    setSessionDraft("conv_b", { text: "beta send", files: [] });
    stubSidebarFetch(sessionRowsPage([]));
    renderWarmComposer({ deferNavigation: true });
    await screen.findByText("alpha transcript");
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "alpha draft" } });
    const surface = transcriptNode();

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    expect(commitLog.at(-1)).toMatchObject({ urlConvId: "conv_a", activeConversationId: "conv_b" });
    expect(window.location.pathname).toBe("/c/conv_b");
    expect(screen.getByText("beta transcript")).toBeInTheDocument();
    expect(screen.queryByText("Loading conversation…")).toBeNull();
    expect(transcriptNode()).toBe(surface);
    expect(screen.getByRole("textbox")).toHaveValue("beta send");
    expect(getSessionDraft("conv_a")?.text).toBe("alpha draft");

    await act(async () => fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" }));

    expect(send).toHaveBeenCalledOnce();
    expect(send.mock.lastCall?.[0]).toBe("beta send");
    expect(send.mock.lastCall?.[3]).toMatchObject({ pinnedConversationId: "conv_b" });
    expect(enqueue).not.toHaveBeenCalled();
    expect(screen.getByRole("textbox")).toHaveValue("");
    expect(getSessionDraft("conv_b")?.text ?? "").toBe("");

    act(() => useChatStore.setState({ sessionStatus: "running" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "beta queue" } });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });

    expect(enqueue).toHaveBeenCalledOnce();
    expect(enqueue.mock.lastCall?.[0]).toBe("beta queue");
    expect(enqueue.mock.lastCall?.[3]).toBe("conv_b");
    expect(send).toHaveBeenCalledOnce();
    expect(screen.getByRole("textbox")).toHaveValue("");
    expect(getSessionDraft("conv_b")?.text ?? "").toBe("");
    expect(commitLog.at(-1)).toMatchObject({ urlConvId: "conv_a", activeConversationId: "conv_b" });
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "beta draft" } });
    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
    expect(commitLog.at(-1)).toMatchObject({ urlConvId: "conv_b", activeConversationId: "conv_b" });
    expect(transcriptNode()).toBe(surface);
    expect(screen.getByRole("textbox")).toHaveValue("beta draft");

    fireEvent.click(screen.getByRole("link", { name: "open alpha" }));
    fireEvent.click(screen.getByRole("link", { name: "finish alpha navigation" }));

    expect(screen.getByRole("textbox")).toHaveValue("alpha draft");
    expect(getSessionDraft("conv_a")?.text).toBe("alpha draft");
    expect(getSessionDraft("conv_b")?.text).toBe("beta draft");
  });

  it("clears command and attachment errors without remounting the transcript", async () => {
    renderWarmComposer();
    let rejectModel!: (error: Error) => void;
    const setModel = vi.fn(
      () =>
        new Promise<void>((_resolve, reject) => {
          rejectModel = reject;
        }),
    );
    useChatStore.setState({ setModel });
    const input = await screen.findByRole("textbox");
    fireEvent.change(input, { target: { value: "/model example-model" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(setModel).toHaveBeenCalledOnce();
    fireEvent.change(input, { target: { value: "/new unexpected" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByText("/new does not accept arguments")).toBeInTheDocument();
    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [new File(["audio"], "recording.wav", { type: "audio/wav" })] },
    });
    expect(screen.getByText(/can't be attached/)).toBeInTheDocument();
    const surfaceBefore = transcriptNode();

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    expect(transcriptNode()).toBe(surfaceBefore);
    expect(screen.queryByText("/new does not accept arguments")).toBeNull();
    expect(screen.queryByText(/can't be attached/)).toBeNull();
    await act(async () => rejectModel(new Error("alpha model update failed")));
    expect(screen.queryByText("alpha model update failed")).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "open alpha" }));
    expect(screen.queryByText("alpha model update failed")).toBeNull();
  });

  it("stops dictation at a warm switch so late transcripts and Escape cannot replace B's draft", () => {
    const recognizers: Recognition[] = [];
    class Recognition extends EventTarget {
      lang = "en-US";
      continuous = false;
      interimResults = false;
      start = vi.fn(() => this.dispatchEvent(new Event("start")));
      stop = vi.fn();
      constructor() {
        super();
        recognizers.push(this);
      }
    }
    vi.stubGlobal("SpeechRecognition", Recognition);
    setSessionDraft("conv_b", { text: "beta draft", files: [] });
    renderWarmComposer();
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "alpha draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    const recognition = recognizers[0]!;
    const surface = transcriptNode();

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    expect(recognition.stop).toHaveBeenCalled();
    expect(transcriptNode()).toBe(surface);
    act(() =>
      recognition.dispatchEvent(
        Object.assign(new Event("result"), {
          resultIndex: 0,
          results: [Object.assign([{ transcript: "late alpha words" }], { isFinal: true })],
        }),
      ),
    );
    expect(screen.getByRole("textbox")).toHaveValue("beta draft");
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Escape" });
    expect(screen.getByRole("textbox")).toHaveValue("beta draft");
    expect(getSessionDraft("conv_b")?.text).toBe("beta draft");
    fireEvent.click(screen.getByRole("link", { name: "open alpha" }));
    expect(screen.getByRole("textbox")).toHaveValue("alpha draft");
  });

  it("does not show A's deferred rewind failure in B", async () => {
    vi.spyOn(sessionsApi, "fetchRewindPrompts").mockResolvedValue({
      prompts: [{ itemId: "item_a", text: "alpha prompt" }],
      olderCursor: null,
    });
    let rejectRewind!: (error: Error) => void;
    const rewind = vi.fn(
      () =>
        new Promise<void>((_resolve, reject) => {
          rejectRewind = reject;
        }),
    );
    useChatStore.setState({ rewindToPrompt: rewind });
    renderWarmComposer({ session: { harness: "claude-sdk" }, info: { session_rewind: true } });
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "/rewind" } });
    fireEvent.keyDown(screen.getByRole("textbox"), { key: "Enter" });
    fireEvent.click(await screen.findByTestId("rewind-prompt"));
    expect(rewind).toHaveBeenCalledWith("item_a");

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    await act(async () => rejectRewind(new Error("alpha rewind failed")));

    expect(screen.getByText("beta transcript")).toBeInTheDocument();
    expect(screen.queryByText("alpha rewind failed")).toBeNull();
  });

  it("starts B's permission and Plan controls idle while A's requests are pending", async () => {
    const permissionRequests: (() => void)[] = [];
    const setPermission = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          permissionRequests.push(resolve);
        }),
    );
    let finishPlan!: () => void;
    const setPlan = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          finishPlan = resolve;
        }),
    );
    useChatStore.setState({ setCodexApprovalMode: setPermission, setCodexPlanMode: setPlan });
    renderWarmComposer({
      session: { harness: "codex-native", labels: { "omnigent.wrapper": "codex-native-ui" } },
    });
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-plan-action"));
    expect(setPlan).toHaveBeenCalledOnce();
    fireEvent.keyDown(screen.getByTestId("composer-permission-chip"), { key: "ArrowDown" });
    fireEvent.click(await screen.findByTestId("composer-permission-option-full-access"));
    expect(setPermission).toHaveBeenCalledOnce();
    expect(screen.getByTestId("composer-permission-chip")).toBeDisabled();

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    expect(screen.getByTestId("composer-permission-chip")).toBeEnabled();
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    expect(screen.getByTestId("composer-plan-action")).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.keyDown(screen.getByTestId("composer-plan-action"), { key: "Escape" });
    fireEvent.keyDown(screen.getByTestId("composer-permission-chip"), { key: "ArrowDown" });
    fireEvent.click(await screen.findByTestId("composer-permission-option-full-access"));
    expect(setPermission).toHaveBeenCalledTimes(2);
    await act(async () => {
      permissionRequests[0]!();
      finishPlan();
    });
    expect(screen.getByTestId("composer-permission-chip")).toBeDisabled();
    await act(async () => permissionRequests[1]!());
    expect(screen.getByTestId("composer-permission-chip")).toBeEnabled();
  });

  it("keeps the composer and typed draft mounted through temp-to-real promotion", () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    const temporaryId = "temp:example";
    seedLiveEntry(temporaryId, "initial transcript");
    useChatStore.setState({ conversationId: temporaryId, boundAgentId: "agent_example" });
    renderPage(qc, {
      initialConversationId: temporaryId,
      deferNavigation: true,
    });
    const input = screen.getByRole("textbox");
    const surface = transcriptNode();
    fireEvent.change(input, { target: { value: "typing during session creation" } });

    act(() => {
      window.history.pushState({}, "", "/c/conv_a");
      useChatStore.setState({ conversationId: "conv_a" });
    });
    expect(isWarmSwitchPending("conv_a", temporaryId, reactRouterRouting.rebasePath)).toBe(true);
    expect(screen.getByRole("textbox")).toBe(input);
    fireEvent.click(screen.getByRole("link", { name: "finish alpha navigation" }));

    expect(screen.getByRole("textbox")).toBe(input);
    expect(input).toHaveValue("typing during session creation");
    expect(transcriptNode()).toBe(surface);
    expect(getSessionDraft("conv_a")?.text).toBe("typing during session creation");
    expect(getSessionDraft(temporaryId)).toBeUndefined();
  });

  it("treats a sidebar click away from a temporary session as a new composer, not promotion", () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    initChatStore(qc);
    const temporaryId = "temp:example";
    seedLiveEntry(temporaryId, "initial transcript");
    seedLiveEntry("conv_b", "beta transcript");
    setSessionDraft("conv_b", { text: "beta draft", files: [] });
    useChatStore.setState({ conversationId: temporaryId, boundAgentId: "agent_example" });
    renderPage(qc, { initialConversationId: temporaryId });
    const input = screen.getByRole("textbox");
    const surface = transcriptNode();
    fireEvent.change(input, { target: { value: "temporary draft" } });

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    expect(screen.getByRole("textbox")).not.toBe(input);
    expect(screen.getByRole("textbox")).toHaveValue("beta draft");
    expect(transcriptNode()).not.toBe(surface);
    expect(getSessionDraft(temporaryId)?.text).toBe("temporary draft");
  });

  it("drops the outgoing session's selection popup while retaining the transcript", () => {
    renderWarmComposer();
    const surface = transcriptNode();
    const range = document.createRange();
    range.selectNodeContents(screen.getByText("alpha transcript"));
    range.getBoundingClientRect = () => new DOMRect(10, 10, 100, 20);
    window.getSelection()?.removeAllRanges();
    window.getSelection()?.addRange(range);
    fireEvent(document, new Event("selectionchange"));
    expect(screen.getByRole("button", { name: "Reply" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
    expect(transcriptNode()).toBe(surface);
  });
});

/** The workspace rail's mask state: skipped contents, rail inertness, placeholder. */
function panelMaskSnapshot() {
  const rail = document.querySelector<HTMLElement>('aside[aria-label="Workspace"]');
  const inner = rail?.querySelector<HTMLElement>("[data-workspace-panel-inner]") ?? null;
  return {
    railState: rail?.getAttribute("data-state") ?? null,
    maximized: rail?.hasAttribute("data-maximized") ?? false,
    masked: inner?.classList.contains("[content-visibility:hidden]") ?? false,
    inert: rail?.hasAttribute("inert") ?? false,
    contentNode: rail?.querySelector<HTMLElement>("[data-workspace-panel-content]") ?? null,
    stripText: rail?.querySelector<HTMLElement>(".workspace-tab-strip")?.textContent ?? "",
  };
}

async function renderOpenPanels(alphaFile = "alpha.txt", betaFile = "beta.txt") {
  vi.stubGlobal("innerWidth", 1800);
  writeSessionWorkspaceState("conv_a", {
    open: true,
    widthPx: 320,
    selectedFilePath: alphaFile,
    openFiles: [alphaFile],
  });
  writeSessionWorkspaceState("conv_b", {
    open: true,
    widthPx: 420,
    selectedFilePath: betaFile,
    openFiles: [betaFile],
  });
  renderHeaderPage(false, [], true, `?file=${alphaFile}`);
  await screen.findByText("alpha transcript");
  await waitFor(() => expect(panelMaskSnapshot().railState).toBe("open"));
}

describe("warm switch panel mask", () => {
  it("hides the outgoing panel contents while pending and reveals them on commit", async () => {
    await renderOpenPanels();
    const before = panelMaskSnapshot();
    expect(before).toMatchObject({ masked: false, inert: false });

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    // The contents stay mounted (same node) but are skipped behind a
    // placeholder; the mask itself performs no URL or persistence work.
    const pending = panelMaskSnapshot();
    expect(pending).toMatchObject({ railState: "open", masked: true, inert: false });
    expect(pending.contentNode).toBe(before.contentNode);
    expect(screen.getByText("Loading workspace…")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/c/conv_b");
    expect(window.location.search).toBe("");
    expect(readSessionWorkspaceState("conv_b")).toMatchObject({
      open: true,
      widthPx: 420,
      selectedFilePath: "beta.txt",
    });

    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));

    const committed = panelMaskSnapshot();
    expect(committed).toMatchObject({ railState: "open", masked: false, inert: false });
    expect(committed.contentNode).toBe(before.contentNode);
    expect(committed.stripText).toContain("beta.txt");
    expect(screen.queryByText("Loading workspace…")).toBeNull();
  });

  it("masks the panel contents even when both sessions restore the same file", async () => {
    await renderOpenPanels("shared.txt", "shared.txt");

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));

    // A matching file alone doesn't clear the mask: the tabs, shells and
    // workspace behind it can still belong to the outgoing session.
    expect(panelMaskSnapshot()).toMatchObject({ railState: "open", masked: true });
    expect(screen.getByText("Loading workspace…")).toBeInTheDocument();
  });

  it("deactivates the outgoing browser behind an open warm-switch mask", async () => {
    writeSessionWorkspaceState("conv_a", {
      open: true,
      rightRailTab: "browser",
      openBrowsers: ["docs"],
      selectedBrowserId: "docs",
    });
    writeSessionWorkspaceState("conv_b", { open: true });
    const browserSetActive = vi.fn().mockResolvedValue({ ok: true });
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserSetActive,
      browserOpenOrNavigate: vi.fn(),
      browserHasView: vi.fn().mockResolvedValue({ exists: true }),
    });
    renderHeaderPage(false, []);
    await waitFor(() => expect(browserSetActive).toHaveBeenCalledWith("browser-tab:conv_a:docs"));
    expect(
      document.querySelector('[data-native-browser-view="browser-tab:conv_a:docs"]'),
    ).not.toBeNull();
    browserSetActive.mockClear();
    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    // Detached once the switch's change settles, before the next paint.
    await waitFor(() => expect(browserSetActive).toHaveBeenCalledWith(null));
    expect(browserSetActive).not.toHaveBeenCalledWith("browser-tab:conv_a:docs");
    expect(document.querySelector("[data-native-browser-view]")).toBeNull();
  });

  it("suppresses the native browser view while masked and restores it after", async () => {
    const browserSetSuppressed = vi.fn().mockResolvedValue({ ok: true });
    vi.stubGlobal("omnigentDesktop", { browserSetSuppressed });
    await renderOpenPanels();
    // The shell's mount resync already pushed the resting state; watch the mask
    // window in isolation.
    browserSetSuppressed.mockClear();

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    // The retained view hides in place during the pending window...
    expect(browserSetSuppressed.mock.calls).toEqual([[true]]);

    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
    // ...and reappears once the commit lifts the mask.
    expect(browserSetSuppressed.mock.calls).toEqual([[true], [false]]);
  });

  it("clears the mask when the user switches back before the commit, keeping the state", async () => {
    await renderOpenPanels();
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(panelMaskSnapshot().maximized).toBe(true);

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    expect(panelMaskSnapshot()).toMatchObject({ masked: true });

    fireEvent.click(screen.getByRole("link", { name: "open alpha" }));

    const back = panelMaskSnapshot();
    expect(back).toMatchObject({
      railState: "open",
      masked: false,
      inert: false,
      maximized: true,
    });
    expect(back.stripText).toContain("alpha.txt");
    expect(screen.queryByText("Loading workspace…")).toBeNull();
    expect(readSessionWorkspaceState("conv_a").widthPx).toBe(320);
    expect(readSessionWorkspaceState("conv_b")).toMatchObject({ open: true, widthPx: 420 });
  });
});

describe("warm switch main column with the tabs sidebar", () => {
  /** A wide desktop window: every min-width query matches and no max-width one does. */
  const stubDesktopWindow = () =>
    vi.spyOn(window, "matchMedia").mockImplementation(
      (query: string) =>
        ({
          matches: query.includes("min-width"),
          media: query,
          onchange: null,
          addEventListener: () => {},
          removeEventListener: () => {},
          addListener: () => {},
          removeListener: () => {},
          dispatchEvent: () => false,
        }) as unknown as MediaQueryList,
    );
  const column = () => {
    const main = document.querySelector<HTMLElement>("main[data-session-id]");
    return {
      session: main?.dataset.sessionId ?? null,
      view: main?.parentElement?.closest<HTMLElement>("[data-main-view]")?.dataset.mainView ?? null,
      chatPaneStrip: main?.hasAttribute("data-chat-pane-strip") ?? false,
    };
  };
  const tabsSidebar: Partial<capabilities.ServerInfo> = {
    features: {
      ...FALLBACK_SERVER_INFO.features,
      workspace_sidebar_v2: true,
      floating_panes: true,
    },
  };

  afterEach(() => {
    setSplitOnScreen("conv_a", false);
    setSplitOnScreen("conv_b", false);
  });

  it("switches the column with the incoming session's panes before the route commits", async () => {
    stubDesktopWindow();
    // B's panes view, kept warm, shows its split; A is a lone chat card.
    setSplitOnScreen("conv_b", true);
    renderHeaderPage(false, [], true, undefined, undefined, undefined, false, tabsSidebar);
    await screen.findByText("alpha transcript");
    expect(column()).toMatchObject({ session: "conv_a", view: "chat" });

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    expect(commitLog.at(-1)).toMatchObject({ urlConvId: "conv_a", activeConversationId: "conv_b" });
    // B's split draws its own cards from the first pending frame, not inside A's card.
    expect(column()).toMatchObject({ session: "conv_b", view: "terminal" });

    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
    expect(column()).toMatchObject({ session: "conv_b", view: "terminal" });
  });

  it("gives a terminal-first incoming session its chat pane row while the switch is pending", async () => {
    stubDesktopWindow();
    renderHeaderPage(
      false,
      [],
      true,
      undefined,
      (client) => {
        const beta = client.getQueryData<Session>(["session", "conv_b"])!;
        client.setQueryData(["session", "conv_b"], {
          ...beta,
          labels: { "omnigent.ui": "terminal" },
        });
      },
      undefined,
      false,
      tabsSidebar,
    );
    await screen.findByText("alpha transcript");
    expect(column()).toMatchObject({ session: "conv_a", chatPaneStrip: false });

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    expect(column()).toMatchObject({ session: "conv_b", chatPaneStrip: true });
  });

  it("keeps the Chat/Terminal switch in the chat pane row, never the header, through the switch", async () => {
    stubDesktopWindow();
    renderHeaderPage(
      false,
      [],
      true,
      undefined,
      (client) => {
        for (const id of ["conv_a", "conv_b"]) {
          const session = client.getQueryData<Session>(["session", id])!;
          client.setQueryData(["session", id], {
            ...session,
            labels: { "omnigent.ui": "terminal" },
          });
        }
      },
      undefined,
      false,
      tabsSidebar,
    );
    await screen.findByText("alpha transcript");
    // The row itself, not <main>, which also carries data-chat-pane-strip.
    const chatPaneRow = () => screen.queryByRole("group", { name: "Chat pane" });
    const switchPlaces = () =>
      [...document.querySelectorAll('[data-testid="view-mode-toggle"]')].map((toggle) =>
        chatPaneRow()?.contains(toggle)
          ? "chat pane row"
          : toggle.closest("header")
            ? "header"
            : "elsewhere",
      );
    expect(switchPlaces()).toEqual(["chat pane row"]);

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    // The switch shows the routed session's view, so it waits for the route; the row keeps its room.
    expect(switchPlaces()).toEqual([]);
    expect(column()).toMatchObject({ session: "conv_b", chatPaneStrip: true });
    const pendingRow = chatPaneRow();
    expect(pendingRow).not.toBeNull();
    expect(pendingRow).not.toHaveAttribute("hidden");
    expect(pendingRow!.closest("main[data-session-id]")).toHaveAttribute(
      "data-session-id",
      "conv_b",
    );

    fireEvent.click(screen.getByRole("link", { name: "finish beta navigation" }));
    expect(switchPlaces()).toEqual(["chat pane row"]);
  });

  it("keeps the column on the routed session without the tabs sidebar", async () => {
    stubDesktopWindow();
    setSplitOnScreen("conv_b", true);
    renderHeaderPage(false, [], true);
    await screen.findByText("alpha transcript");

    fireEvent.click(screen.getByRole("link", { name: "open beta" }));
    expect(column().session).toBe("conv_a");
  });
});
