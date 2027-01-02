import type * as TerminalsModule from "@/hooks/useTerminals";
import type * as SessionsApi from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import type * as ConversationEntryStateModule from "@/hooks/useConversationEntryState";
import type * as FilesPanelModule from "@/shell/FilesPanel";
import type * as GridSessionsModule from "./GridSessionsContext";
import type * as IdentityModule from "@/lib/identity";
import {
  type ComponentProps,
  type ReactElement,
  type ReactNode,
  useContext,
  useState,
} from "react";
import {
  act,
  cleanup,
  fireEvent,
  render as renderComponent,
  screen,
  within,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { emitUiOpenFile } from "@/lib/uiFileRequests";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, onTestFinished, vi } from "vitest";
import { type FileNavigationGuard, FileViewerContext } from "@/shell/FileViewerContext";
import type { WorkspacePanel } from "@/shell/WorkspacePanel";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { RearrangeableGrid } from "./GridWorkspace";
import { splitGrid } from "./gridLayout";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useTerminalFirst } from "@/shell/TerminalFirstContext";
import { retrySession, updateSession } from "@/lib/sessionsApi";
import { toast } from "sonner";
import { revealFolderInFilesPanel } from "@/shell/FilesPanel";
import { selectPullRequestInPanel } from "@/shell/selectPullRequestInPanel";
import { conversationRegistry } from "@/store/conversationRegistry";
import { gridCellComposerKey, useChatStore } from "@/store/chatStore";
import { clearSessionDrafts, setSessionDraft } from "@/lib/sessionDrafts";
import { registerClaudeDraftTerminal } from "@/lib/claudeTerminalDraft";
import { requestSandboxWake } from "@/hooks/useSandboxAutoWake";
import { resetSandboxResumes, resumeSandbox, useSandboxResumeStore } from "@/store/sandboxResume";

const queryClient = new QueryClient();
const LINKED_PR = "https://github.com/example/app/pull/42";

function render(ui: ReactElement) {
  return renderComponent(ui, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });
}

const fixture = vi.hoisted(() => ({
  labels: {} as Record<string, string>,
  permissionLevel: null as number | null,
  terminals: [] as TerminalsModule.TerminalInfo[],
  terminalPending: false,
  composerDisabled: false,
  transcriptField: false,
  hostOnline: undefined as boolean | undefined,
  livenessKind: "online",
  sessionStatus: undefined as string | undefined,
  failedChat: "",
  failedTerminal: "",
  renderError: new Error("Grid surface render failed"),
  // Set while a cell's viewer holds unsaved edits and is asking to discard them.
  discardEdits: null as (() => void) | null,
  // Kills the grid's shell close confirmation requested, by terminal id.
  deleteTerminal: vi.fn((_terminalId: string) => Promise.resolve()),
  // Sessions the viewer can't edit, and each session's sandbox launch.
  readOnlySessions: [] as string[],
  launches: {} as Record<string, { stage: string; error: null }>,
  inferenceConfigured: undefined as boolean | undefined,
}));
vi.mock("@/lib/sessionsApi", async (original) => ({
  ...(await original<typeof SessionsApi>()),
  retrySession: vi.fn(async () => ({ recovered: true })),
  updateSession: vi.fn(async () => ({ labels: {} })),
}));
vi.mock("@/components/HostBadge", () => ({
  HostBadge: ({
    sessionId,
    readOnly,
    launch,
    starting,
  }: {
    sessionId: string;
    readOnly?: boolean;
    launch?: { stage: string } | null;
    starting?: boolean;
  }) => (
    <span>
      Host for {sessionId}
      {readOnly && " (status only)"}
      {starting && " (starting)"}
      {launch && ` (launch ${launch.stage})`}
      {launch === undefined && " (launch omitted)"}
    </span>
  ),
}));
vi.mock("@/components/blocks/TerminalView", () => ({
  TerminalView: ({
    sessionId,
    active,
    readOnly,
  }: {
    sessionId: string;
    active: boolean;
    readOnly: boolean;
  }) => {
    if (sessionId === fixture.failedTerminal) throw fixture.renderError;
    return <textarea aria-label="Terminal input" data-active={active} readOnly={readOnly} />;
  },
}));

vi.mock("@/canvas/CanvasWorkspace", () => ({ CanvasWorkspace: () => null }));
// The runner's answer before a shell closes; unknown by default, so every close asks.
const shellRead = vi.hoisted(() => ({
  status: 200,
  body: { state: "unknown" } as Record<string, unknown>,
  asked: [] as string[],
}));
vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    authenticatedFetch: (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (!url.endsWith("/shell")) return actual.authenticatedFetch(input, init);
      shellRead.asked.push(url);
      return Promise.resolve(
        new Response(JSON.stringify(shellRead.body), {
          status: shellRead.status,
          headers: { "Content-Type": "application/json" },
        }),
      );
    },
  };
});
vi.mock("@/shell/selectPullRequestInPanel", () => ({ selectPullRequestInPanel: vi.fn() }));
vi.mock("@/shell/FilesPanel", async (original) => ({
  ...(await original<typeof FilesPanelModule>()),
  revealFolderInFilesPanel: vi.fn(),
}));
vi.mock("@/hooks/useSidebarData", () => ({
  useLoadedConversations: () => ({}),
  useOptionalLoadedConversations: () => undefined,
}));

vi.mock("@/hooks/useSession", () => ({
  useSession: (id: string) => ({
    session: {
      id,
      title: id,
      harness: "claude-native",
      agentId: `agent-${id}`,
      labels: fixture.labels,
      permissionLevel: fixture.permissionLevel,
      inferenceConfigured: fixture.inferenceConfigured,
      status: fixture.sessionStatus,
    },
  }),
  useRootSessionId: (id: string) => id,
  sessionQueryOptions: (id: string) => ({
    queryKey: ["session", id],
    queryFn: async () => ({ id, title: id }),
  }),
}));
vi.mock("@/hooks/usePermissions", () => ({
  useCanEdit: (id: string) => !fixture.readOnlySessions.includes(id),
}));
vi.mock("@/hooks/useConversationEntryState", async (importOriginal) => ({
  // The real value hook: the cell's picker reads each session's registry entry.
  ...(await importOriginal<typeof ConversationEntryStateModule>()),
  useConversationEntryState: (id: string) => ({
    terminalPending: fixture.terminalPending,
    claudePermissionMode: "default",
    sandboxStatus: fixture.launches[id] ?? null,
  }),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useRunnerHealthRegistration: () => {},
  useSessionRunnerOnline: () => true,
  useSessionHostOnline: () => fixture.hostOnline,
}));
vi.mock("@/hooks/useBrowserAgentRelay", () => ({ useBrowserAgentRelay: () => {} }));
vi.mock("@/hooks/useSessionLiveness", () => ({
  livenessRowFromSession: () => null,
  useSessionLiveness: () => ({ kind: fixture.livenessKind }),
}));
vi.mock("@/hooks/useChildSessions", () => ({ useChildSessions: () => ({ children: [] }) }));
vi.mock("@/hooks/useWorkspaceChangedFiles", () => ({
  useWorkspaceEnvironment: () => ({ data: { available: true, root: "/workspace" } }),
  useWorkspaceChangedFiles: () => ({ data: { data: [] } }),
}));
vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  ...(await importOriginal<typeof TerminalsModule>()),
  useTerminals: () => ({ terminals: fixture.terminals }),
  useDeleteTerminal: () => ({ mutateAsync: fixture.deleteTerminal }),
}));
vi.mock("./GridSessionsContext", async (original) => ({
  ...(await original<typeof GridSessionsModule>()),
  useGridSessions: () => {
    const [selectedSessionId, selectSession] = useState("first");
    return { closePane: vi.fn(), selectedSessionId, selectSession };
  },
}));
vi.mock("@/components/chat/SideChatPane", () => ({
  SideChatPane: ({
    childId,
    gridComposer,
  }: {
    childId: string;
    gridComposer?: {
      leading?: ReactNode;
      trailing?: ReactNode;
      cyclePermissionMode?: () => boolean;
    };
  }) => {
    const context = useContext(FileViewerContext)!;
    const terminal = useTerminalFirst();
    if (childId === fixture.failedChat) throw fixture.renderError;
    return (
      <>
        <textarea
          aria-label="Message"
          data-composer-input=""
          disabled={fixture.composerDisabled}
          onKeyDown={(event) => {
            if (event.key === "Tab" && event.shiftKey && gridComposer?.cyclePermissionMode?.())
              event.preventDefault();
          }}
        />
        {fixture.transcriptField && <textarea aria-label="Transcript field" />}
        <button type="button" onClick={() => terminal?.setView("terminal")}>
          Open terminal dialog
        </button>
        <button type="button" onClick={() => context.openFile("notes.md", { line: 7, endLine: 9 })}>
          Open citation
        </button>
        <button type="button" onClick={() => context.registerNavigationGuard?.(() => {})}>
          Block navigation
        </button>
        <button
          type="button"
          onClick={() =>
            context.registerNavigationGuard?.((_path, _options, navigate) => {
              fixture.discardEdits = navigate;
            })
          }
        >
          Edit file
        </button>
        <button type="button" onClick={() => context.openFolder?.("/workspace/experimental")}>
          Open folder
        </button>
        <button type="button" onClick={() => context.openGithubTab(LINKED_PR)}>
          Open PR
        </button>
        {gridComposer?.leading}
        {gridComposer?.trailing}
      </>
    );
  },
}));
// The tabs sidebar's routing: off unless a test turns the flag on.
const tabsRouting = vi.hoisted(() => ({
  enabled: false,
  routes: [] as [string, ...unknown[]][],
  hosts: [] as {
    conversationId: string;
    bindsHistory?: boolean;
    open?: boolean;
    openTerminalTab?: (key: string) => void;
  }[],
}));
vi.mock("@/shell/workspaceTabsRouting", () => ({
  useTabsSidebar: () => tabsRouting.enabled,
  LazyWorkspaceTabsHost: (props: {
    conversationId: string;
    bindsHistory?: boolean;
    open?: boolean;
    openTerminalTab?: (key: string) => void;
  }) => {
    tabsRouting.hosts.push(props);
    return <aside aria-label="Workspace tabs" data-testid={`tabs-${props.conversationId}`} />;
  },
  routeToWorkspaceTabs: async (open: (tabs: Record<string, unknown>) => Promise<unknown>) => {
    const record =
      (name: string) =>
      async (...args: unknown[]) => {
        tabsRouting.routes.push([name, ...args]);
        return { ok: true };
      };
    await open({
      isWorkspacePage: (value: string | null) => value === "files" || value === "github",
      openWorkspacePage: record("openWorkspacePage"),
      openWorkspaceFileLink: record("openWorkspaceFileLink"),
      openWorkspaceTerminal: record("openWorkspaceTerminal"),
      showWorkspacePullRequests: record("showWorkspacePullRequests"),
    });
  },
}));
vi.mock("@/shell/WorkspacePanel", () => ({
  WorkspacePanel: (props: ComponentProps<typeof WorkspacePanel>) => {
    const [draft, setDraft] = useState("");
    return (
      <aside
        aria-label="Workspace"
        aria-hidden={!props.open}
        data-testid={`workspace-${props.conversationId}`}
        data-maximized={String(props.maximized)}
        data-width={props.width}
        data-terminal={props.selectedTerminalKey ?? ""}
        data-tab={props.rightRailTab ?? ""}
        data-end-line={props.filePosition?.endLine}
      >
        <span>{props.selectedFilePath ?? "No file"}</span>
        <span>{props.filePosition?.line}</span>
        <span>{props.agentId}</span>
        <input
          aria-label="File draft"
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
        />
        <div {...props.handleProps} />
        <button type="button" onClick={() => props.openFileViewer("other.md")}>
          Open other
        </button>
        <button type="button" onClick={() => props.onCloseFile(props.selectedFilePath!)}>
          Close file
        </button>
        <button type="button" onClick={props.onToggleMaximized}>
          Maximize
        </button>
        <button
          type="button"
          onClick={() => props.onCloseTerminals(props.openTerminals, { onConfirmed: vi.fn() })}
        >
          Close shells
        </button>
        <button type="button" onClick={() => props.openTerminalTab("terminal:terminal_b")}>
          Select shell b
        </button>
        <button
          type="button"
          onClick={() =>
            props.onCloseTerminal(props.selectedTerminalKey!, { onConfirmed: vi.fn() })
          }
        >
          Close selected shell
        </button>
      </aside>
    );
  },
}));

afterEach(() => {
  cleanup();
  queryClient.clear();
  localStorage.clear();
  sessionStorage.clear();
  fixture.labels = {};
  fixture.permissionLevel = null;
  fixture.terminals = [];
  fixture.terminalPending = false;
  fixture.composerDisabled = false;
  fixture.transcriptField = false;
  fixture.hostOnline = undefined;
  fixture.livenessKind = "online";
  fixture.sessionStatus = undefined;
  fixture.failedChat = "";
  fixture.failedTerminal = "";
  fixture.discardEdits = null;
  fixture.deleteTerminal = vi.fn((_terminalId: string) => Promise.resolve());
  fixture.readOnlySessions = [];
  fixture.launches = {};
  fixture.inferenceConfigured = undefined;
  shellRead.status = 200;
  shellRead.body = { state: "unknown" };
  shellRead.asked = [];
  vi.restoreAllMocks();
});

/** A two-cell grid of "first" and "second". */
const twoCellGrid = () => (
  <MemoryRouter>
    <TooltipProvider>
      <RearrangeableGrid
        grid={{ id: "two-cells", layout: splitGrid("first", "first", "second", "right")! }}
      />
    </TooltipProvider>
  </MemoryRouter>
);

it("shows each cell's session controls and targets that session's permission mode", async () => {
  fixture.labels = { "omnigent.wrapper": "claude-code-native-ui" };
  document.title = "Single session";
  const view = render(twoCellGrid());
  // Named from the cells' snapshots; neither session is on a loaded sidebar page.
  await waitFor(() => expect(document.title).toBe("first + second"));
  const second = within(screen.getByRole("region", { name: "second" }));
  expect(second.getByText("Host for second")).toBeInTheDocument();
  expect(second.getByRole("button", { name: "Configure session" })).toBeEnabled();
  fireEvent.pointerDown(second.getByRole("button", { name: "Permission mode: Manual" }), {
    button: 0,
  });
  fireEvent.click(screen.getByTestId("composer-permission-option-auto"));
  await waitFor(() =>
    expect(updateSession).toHaveBeenCalledWith("second", { claudePermissionMode: "auto" }),
  );
  // A rejected switch reports why and frees the chip for another try.
  const toastError = vi.spyOn(toast, "error").mockReturnValue("error");
  vi.mocked(updateSession).mockRejectedValueOnce(new Error("Runner unavailable"));
  const chip = () => second.getByRole("button", { name: "Permission mode: Manual" });
  fireEvent.pointerDown(chip(), { button: 0 });
  fireEvent.click(screen.getByTestId("composer-permission-option-plan"));
  await waitFor(() => expect(toastError).toHaveBeenCalledWith("Runner unavailable"));
  await waitFor(() => expect(chip()).toBeEnabled());
  // Only the owner can switch modes.
  fixture.permissionLevel = 2;
  view.rerender(twoCellGrid());
  expect(chip()).toBeDisabled();
  fixture.permissionLevel = null;
  // Like the main composer, an unreachable session's chip can't switch modes.
  fixture.livenessKind = "host_offline";
  view.rerender(twoCellGrid());
  expect(second.getByRole("button", { name: "Permission mode: Manual" })).toBeDisabled();
  view.unmount();
  // The next page sets its own title; until then the tab shows the app name.
  expect(document.title).toBe("Omnigent");
});

it("gives each cell its own host-switch access and launch progress", () => {
  fixture.readOnlySessions = ["first"];
  fixture.launches = { second: { stage: "provisioning", error: null } };
  render(twoCellGrid());
  // The active cell's name gains an " (active)" suffix, hence the prefix match.
  const first = within(screen.getByRole("region", { name: /^first/ }));
  const second = within(screen.getByRole("region", { name: "second" }));
  // A cell with no launch passes null, so its badge never shows the open session's.
  expect(first.getByText("Host for first (status only)")).toBeInTheDocument();
  expect(second.getByText("Host for second (launch provisioning)")).toBeInTheDocument();
});

it("opens each cell with its session's saved draft", () => {
  onTestFinished(clearSessionDrafts);
  setSessionDraft("second", { text: "half-typed", files: [] });
  render(twoCellGrid());
  const composers = useChatStore.getState().sideChatComposers;
  expect(composers[gridCellComposerKey("second")]?.text).toBe("half-typed");
  expect(composers[gridCellComposerKey("first")]).toBeUndefined();
});

it("opens agent-requested files only in the active workspace and respects navigation guards", () => {
  render(
    <MemoryRouter>
      <TooltipProvider>
        <RearrangeableGrid
          grid={{ id: "ui-files", layout: splitGrid("first", "first", "second", "right")! }}
        />
      </TooltipProvider>
    </MemoryRouter>,
  );
  act(() => emitUiOpenFile({ type: "ui_open_file", path: "background.md" }, "second"));
  expect(screen.getByTestId("workspace-second")).not.toHaveTextContent("background.md");
  act(() => emitUiOpenFile({ type: "ui_open_file", path: "guide.md" }, "first"));
  expect(screen.getByTestId("workspace-first")).toHaveTextContent("guide.md");
  fireEvent.click(
    within(screen.getByRole("region", { name: "first (active)" })).getByText("Block navigation"),
  );
  act(() => emitUiOpenFile({ type: "ui_open_file", path: "blocked.md" }, "first"));
  expect(screen.getByTestId("workspace-first")).toHaveTextContent("guide.md");
  expect(screen.getByTestId("workspace-first")).not.toHaveTextContent("blocked.md");
});

/** The shell's file-viewer context, collecting the guards registered with it. */
function shellFileViewerContext(guards: Set<FileNavigationGuard>) {
  return {
    openFile: vi.fn(),
    registerNavigationGuard: (guard: FileNavigationGuard) => {
      guards.add(guard);
      return () => void guards.delete(guard);
    },
    openGithubTab: vi.fn(),
    isChangedPath: () => false,
    conversationId: undefined,
    workspaceRoot: null,
    workspaceHome: null,
  };
}

it("asks each cell's viewer before the shell's Close leaves the grid", () => {
  // Stands in for AppShell: its Close runs every registered guard, then leaves.
  const shellGuards = new Set<FileNavigationGuard>();
  const shellContext = shellFileViewerContext(shellGuards);
  const leave = vi.fn();
  const closeFromShell = () => {
    const guards = [...shellGuards];
    const next = (index: number): void => {
      const guard = guards[index];
      if (guard) guard(null, undefined, () => next(index + 1));
      else leave();
    };
    next(0);
  };
  render(
    <MemoryRouter>
      <TooltipProvider>
        <FileViewerContext.Provider value={shellContext}>
          <RearrangeableGrid
            grid={{ id: "dirty-close", layout: splitGrid("first", "first", "second", "right")! }}
          />
        </FileViewerContext.Provider>
      </TooltipProvider>
    </MemoryRouter>,
  );
  const second = screen.getByRole("region", { name: "second" });
  fireEvent.click(within(second).getByText("Edit file"));

  // Keep editing: the viewer never calls back, so the grid stays.
  act(() => closeFromShell());
  expect(fixture.discardEdits).not.toBeNull();
  expect(leave).not.toHaveBeenCalled();

  // Discard changes: leaving goes ahead.
  act(() => fixture.discardEdits?.());
  expect(leave).toHaveBeenCalledOnce();
});

it("closes workspace tabs without asking the viewer again", () => {
  // The workspace panel asks the file on screen before it closes, once per batch, so the
  // grid's own close must not ask again and replace that viewer's pending action.
  render(
    <MemoryRouter>
      <TooltipProvider>
        <RearrangeableGrid
          grid={{ id: "close-unguarded", layout: splitGrid("first", "first", "second", "right")! }}
        />
      </TooltipProvider>
    </MemoryRouter>,
  );
  const first = within(screen.getByRole("region", { name: "first (active)" }));
  fireEvent.click(first.getByText("Open citation"));
  const workspace = screen.getByTestId("workspace-first");
  expect(workspace).toHaveTextContent("notes.md");
  fireEvent.click(first.getByText("Edit file"));

  fireEvent.click(within(workspace).getByText("Close file"));
  expect(fixture.discardEdits).toBeNull();
  expect(workspace).toHaveTextContent("No file");
});

it("asks once before a bulk shell close and kills nothing when cancelled", async () => {
  vi.spyOn(console, "info").mockImplementation(() => {});
  fixture.terminals = [
    { id: "terminal_a", name: "a", session: "main", running: true },
    { id: "terminal_b", name: "b", session: "main", running: true },
  ];
  render(twoCellGrid());
  const workspace = screen.getByTestId("workspace-first");

  fireEvent.click(within(workspace).getByText("Close shells"));
  expect(await screen.findByRole("dialog")).toHaveTextContent("Close 2 shells?");
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(fixture.deleteTerminal).not.toHaveBeenCalled();

  fireEvent.click(within(workspace).getByText("Close shells"));
  fireEvent.click(await screen.findByRole("button", { name: "Close shells" }));
  expect(fixture.deleteTerminal.mock.calls).toEqual([["terminal_a"], ["terminal_b"]]);
});

it("keeps a shell selected while an earlier close is still deleting", async () => {
  vi.spyOn(console, "info").mockImplementation(() => {});
  fixture.terminals = [
    { id: "terminal_a", name: "a", session: "main", running: true },
    { id: "terminal_b", name: "b", session: "main", running: true },
  ];
  let finishDelete = () => {};
  fixture.deleteTerminal = vi.fn(
    () =>
      new Promise<void>((resolve) => {
        finishDelete = resolve;
      }),
  );
  writeSessionWorkspaceState("first", { selectedTerminalKey: "terminal:terminal_a" });
  render(twoCellGrid());
  const workspace = screen.getByTestId("workspace-first");

  fireEvent.click(within(workspace).getByText("Close selected shell"));
  fireEvent.click(await screen.findByRole("button", { name: "Close shell" }));
  expect(fixture.deleteTerminal.mock.calls).toEqual([["terminal_a"]]);
  fireEvent.click(within(workspace).getByText("Select shell b"));
  expect(workspace).toHaveAttribute("data-terminal", "terminal:terminal_b");

  await act(async () => finishDelete());
  expect(workspace).toHaveAttribute("data-terminal", "terminal:terminal_b");
});

it("asks about a bulk shell close when the server can't inspect shells", async () => {
  vi.spyOn(console, "info").mockImplementation(() => {});
  fixture.terminals = [
    { id: "terminal_a", name: "a", session: "main", running: true },
    { id: "terminal_b", name: "b", session: "main", running: true },
  ];
  // An older server has no shell route.
  shellRead.status = 404;
  shellRead.body = { detail: "Not Found" };
  render(twoCellGrid());
  fireEvent.click(within(screen.getByTestId("workspace-first")).getByText("Close shells"));
  expect(await screen.findByRole("dialog")).toHaveTextContent("Close 2 shells?");
  expect(shellRead.asked).toHaveLength(2);
  expect(fixture.deleteTerminal).not.toHaveBeenCalled();
});

it("closes idle shells without asking and asks about a busy one, naming its job", async () => {
  vi.spyOn(console, "info").mockImplementation(() => {});
  fixture.terminals = [{ id: "terminal_a", name: "a", session: "main", running: true }];
  shellRead.body = { state: "busy", foreground: "vim", background_jobs: 0 };
  const { unmount } = render(twoCellGrid());
  fireEvent.click(within(screen.getByTestId("workspace-first")).getByText("Close shells"));
  await waitFor(() => expect(screen.getByRole("dialog")).toHaveTextContent("vim is running in a"));
  expect(fixture.deleteTerminal).not.toHaveBeenCalled();
  unmount();

  shellRead.body = { state: "idle" };
  render(twoCellGrid());
  fireEvent.click(within(screen.getByTestId("workspace-first")).getByText("Close shells"));
  await waitFor(() => expect(fixture.deleteTerminal.mock.calls).toEqual([["terminal_a"]]));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(shellRead.asked).toHaveLength(2);
});

it("opens chat-linked folders and PRs in that pane's workspace", () => {
  writeSessionWorkspaceState("first", { rightRailTab: "subagents" });
  render(
    <MemoryRouter>
      <TooltipProvider>
        <RearrangeableGrid
          grid={{ id: "folder-link", layout: splitGrid("first", "first", "second", "right")! }}
        />
      </TooltipProvider>
    </MemoryRouter>,
  );

  const first = within(screen.getByRole("region", { name: "first (active)" }));
  fireEvent.click(first.getByText("Block navigation"));
  fireEvent.click(first.getByText("Open folder"));
  fireEvent.click(first.getByText("Open PR"));
  expect(revealFolderInFilesPanel).not.toHaveBeenCalledWith("first", expect.anything());
  expect(selectPullRequestInPanel).not.toHaveBeenCalled();
  expect(screen.getByTestId("workspace-first")).toHaveAttribute("data-tab", "subagents");
  expect(screen.getByTestId("workspace-first")).toHaveAttribute("aria-hidden", "true");

  fireEvent.click(within(screen.getByRole("region", { name: "second" })).getByText("Open folder"));

  expect(revealFolderInFilesPanel).toHaveBeenCalledWith("second", "/workspace/experimental");
  const workspace = screen.getByRole("complementary", { name: "Workspace" });
  expect(workspace).toHaveAttribute("data-testid", "workspace-second");
  expect(workspace).toHaveAttribute("data-tab", "files");
  expect(workspace).toHaveTextContent("No file");

  fireEvent.click(
    within(screen.getByRole("region", { name: "second (active)" })).getByText("Open PR"),
  );
  expect(selectPullRequestInPanel).toHaveBeenCalledWith(queryClient, "second", LINKED_PR);
  expect(workspace).toHaveAttribute("data-tab", "github");
});

/** Renders the two-cell grid with both cells on claude-native sessions in "Manual" mode. */
function renderClaudeCells() {
  fixture.labels = { "omnigent.wrapper": "claude-code-native-ui" };
  for (const id of ["first", "second"]) {
    conversationRegistry.acquire(id).setState({ claudePermissionMode: "default" });
  }
  onTestFinished(() => conversationRegistry.clear());
  vi.mocked(updateSession).mockClear();
  return render(twoCellGrid());
}

/** Shift+Tab in the named cell's composer; false when the cell took the key. */
function pressShiftTab(cellName: string) {
  return fireEvent.keyDown(
    within(screen.getByRole("region", { name: cellName })).getByLabelText("Message"),
    { key: "Tab", shiftKey: true },
  );
}

/** Waits until the named cell's chip is enabled, so its switch has settled. */
async function settled(cellName: string) {
  await waitFor(() =>
    expect(
      within(screen.getByRole("region", { name: cellName })).getByRole("button", {
        name: "Permission mode: Manual",
      }),
    ).toBeEnabled(),
  );
}

/** A PATCH response in which the server confirms *mode* for a claude-native session. */
const claudeSessionConfirming = (mode: string) =>
  ({ labels: { "omnigent.claude_native.permission_mode": mode } }) as unknown as Session;

it("steps only the Shift+Tab cell's session to its next mode, for its owner and while reachable", async () => {
  const view = renderClaudeCells();
  expect(pressShiftTab("second")).toBe(false);
  await waitFor(() =>
    expect(updateSession).toHaveBeenCalledWith("second", { claudePermissionMode: "auto" }),
  );
  expect(updateSession).toHaveBeenCalledTimes(1);
  await settled("second");

  // The mocked PATCH cleared this cell's mode; restore it so only the gate can stop a press.
  // Only the owner can switch modes.
  conversationRegistry.acquire("second").setState({ claudePermissionMode: "default" });
  fixture.permissionLevel = 2;
  view.rerender(twoCellGrid());
  expect(pressShiftTab("second")).toBe(true);
  // Like the main composer, an unreachable session doesn't cycle.
  conversationRegistry.acquire("second").setState({ claudePermissionMode: "default" });
  fixture.permissionLevel = null;
  fixture.livenessKind = "host_offline";
  view.rerender(twoCellGrid());
  expect(pressShiftTab("second")).toBe(true);
  expect(updateSession).toHaveBeenCalledTimes(1);
  view.unmount();
});

it("holds a cell's Shift+Tab while its switch is in flight", () => {
  const view = renderClaudeCells();
  vi.mocked(updateSession).mockReturnValueOnce(new Promise<never>(() => {}));
  expect(pressShiftTab("second")).toBe(false);
  expect(pressShiftTab("second")).toBe(false);
  expect(updateSession).toHaveBeenCalledTimes(1);
  view.unmount();
});

it("moves a cell past the mode its session refused on the next Shift+Tab", async () => {
  const toastError = vi.spyOn(toast, "error").mockReturnValue("error");
  const view = renderClaudeCells();
  vi.mocked(updateSession).mockRejectedValueOnce(new Error("Runner unavailable"));
  pressShiftTab("second");
  await waitFor(() => expect(toastError).toHaveBeenCalledWith("Runner unavailable"));
  await settled("second");
  pressShiftTab("second");
  await waitFor(() =>
    expect(updateSession).toHaveBeenLastCalledWith("second", {
      claudePermissionMode: "acceptEdits",
    }),
  );
  view.unmount();
});

it("steps a cell on from the mode its session confirmed", async () => {
  const view = renderClaudeCells();
  vi.mocked(updateSession).mockResolvedValueOnce(claudeSessionConfirming("auto"));
  pressShiftTab("second");
  await settled("second");
  pressShiftTab("second");
  await waitFor(() =>
    expect(updateSession).toHaveBeenLastCalledWith("second", {
      claudePermissionMode: "acceptEdits",
    }),
  );
  view.unmount();
});

it("moves a cell past the mode its session confirmed as a different one", async () => {
  const view = renderClaudeCells();
  // The server kept the session in Manual rather than the requested Auto.
  vi.mocked(updateSession).mockResolvedValueOnce(claudeSessionConfirming("default"));
  pressShiftTab("second");
  await settled("second");
  pressShiftTab("second");
  await waitFor(() =>
    expect(updateSession).toHaveBeenLastCalledWith("second", {
      claudePermissionMode: "acceptEdits",
    }),
  );
  view.unmount();
});

it("keeps cell views, input, permissions and shortcut targets independent", async () => {
  writeSessionWorkspaceState("first", { selectedTerminalKey: "terminal:terminal_tui_main" });
  fixture.labels = { "omnigent.ui": "terminal" };
  fixture.terminals = [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }];
  const grid = { id: "terminal-grid", layout: splitGrid("first", "first", "second", "right")! };
  const tree = (layout = grid.layout) => (
    <MemoryRouter>
      <TooltipProvider>
        <RearrangeableGrid grid={{ ...grid, layout }} />
      </TooltipProvider>
    </MemoryRouter>
  );
  const rendered = render(tree());
  const first = screen.getByRole("region", { name: "first (active)" });
  const second = screen.getByRole("region", { name: "second" });
  expect(screen.getByTestId("workspace-first")).toHaveAttribute("data-terminal", "");
  fireEvent.change(within(first).getByLabelText("Message"), { target: { value: "Keep draft" } });
  fireEvent.click(within(first).getByRole("button", { name: "Terminal view" }));
  const terminal = await within(first).findByLabelText("Terminal input");
  expect(terminal).toHaveAttribute("data-active", "true");
  expect(terminal).not.toHaveAttribute("readonly");
  expect(within(second).getByLabelText("Message")).toBeVisible();
  fireEvent.click(within(second).getByRole("button", { name: "Open terminal dialog" }));
  expect(terminal).toHaveAttribute("data-active", "false");
  expect(await within(second).findByLabelText("Terminal input")).toHaveAttribute(
    "data-active",
    "true",
  );
  fireEvent.keyDown(window, { code: "Backslash", ctrlKey: true, altKey: true });
  expect(within(second).getByLabelText("Message")).toBeVisible();
  expect(terminal).toBeVisible();
  fireEvent.click(within(first).getByRole("button", { name: "Chat view" }));
  expect(within(first).getByLabelText("Message")).toHaveValue("Keep draft");
  fireEvent.click(within(first).getByRole("button", { name: "Terminal view" }));
  expect(within(first).getByLabelText("Terminal input")).toBe(terminal);
  fixture.permissionLevel = 2;
  rendered.rerender(tree(splitGrid("second", "second", "first", "right")!));
  expect(within(first).getByLabelText("Terminal input")).toBe(terminal);
  expect(terminal).toHaveAttribute("readonly");
  rendered.unmount();
  render(tree());
  expect(
    screen.getByRole("region", { name: "first (active)" }).querySelector('[data-visible="true"]'),
  ).not.toBeNull();
  expect(
    within(screen.getByRole("region", { name: "second" })).getByLabelText("Message"),
  ).toBeVisible();
});

it("moves a Claude Code cell's draft into its terminal input and back to chat", () => {
  fixture.labels = { "omnigent.ui": "terminal", "omnigent.wrapper": "claude-code-native-ui" };
  const rule = "─".repeat(40);
  let rows = [rule, "❯", rule];
  let screenWritten = () => {};
  const pasted: string[] = [];
  const sent: string[] = [];
  onTestFinished(
    registerClaudeDraftTerminal("first", {
      readScreen: () => ({ rows, typedRows: rows }),
      pasteCommand: (text, onResult) => {
        pasted.push(text);
        onResult(null);
        return () => {};
      },
      sendInput: (data) => {
        sent.push(data);
        return true;
      },
      onScreenWrite: (listener) => {
        screenWritten = listener;
        return () => {};
      },
      lastActivity: () => ({ inputAt: 0, outputAt: 0 }),
    }),
  );
  onTestFinished(clearSessionDrafts);
  render(twoCellGrid());
  const first = within(screen.getByRole("region", { name: "first (active)" }));
  const composerKey = gridCellComposerKey("first");
  const composerText = () => useChatStore.getState().sideChatComposers[composerKey]?.text ?? "";
  act(() =>
    useChatStore.getState().updateSideChatComposer(composerKey, () => ({
      text: "Grid draft",
      files: [],
    })),
  );
  fireEvent.click(first.getByRole("button", { name: "Terminal view" }));
  expect(pasted).toEqual(["Grid draft"]);
  rows = [rule, "❯ Grid draft", rule];
  act(() => screenWritten());
  expect(composerText()).toBe("");
  fireEvent.click(first.getByRole("button", { name: "Chat view" }));
  expect(sent).toHaveLength(1);
  expect(composerText()).toBe("Grid draft");
});

it.each(["chat", "terminal"])(
  "contains a grid %s render failure without losing healthy drafts or cell controls",
  async (surface) => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    const suppressExpectedError = (event: ErrorEvent) => {
      if (event.error === fixture.renderError) event.preventDefault();
    };
    window.addEventListener("error", suppressExpectedError);
    onTestFinished(() => window.removeEventListener("error", suppressExpectedError));
    fixture.labels = { "omnigent.ui": "terminal" };
    fixture.terminals = [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }];
    const tree = () => (
      <MemoryRouter>
        <TooltipProvider>
          <RearrangeableGrid
            grid={{ id: "render-failure", layout: splitGrid("first", "first", "second", "right")! }}
          />
        </TooltipProvider>
      </MemoryRouter>
    );
    const view = render(tree());
    const first = screen.getByRole("region", { name: "first (active)" });
    const second = screen.getByRole("region", { name: "second" });
    const chat = within(first).getByLabelText("Message");
    const neighborChat = within(second).getByLabelText("Message");
    fireEvent.change(chat, { target: { value: "Chat draft" } });
    fireEvent.change(neighborChat, { target: { value: "Neighbor draft" } });
    fireEvent.click(within(first).getByText("Open citation"));
    const workspaceDraft = within(screen.getByTestId("workspace-first")).getByLabelText(
      "File draft",
    );
    fireEvent.change(workspaceDraft, { target: { value: "Unsaved file" } });
    fireEvent.click(within(first).getByRole("button", { name: "Terminal view" }));
    const terminal = await within(first).findByLabelText("Terminal input");
    fireEvent.change(terminal, { target: { value: "Terminal draft" } });
    if (surface === "chat") {
      fireEvent.click(within(first).getByRole("button", { name: "Chat view" }));
      fixture.failedChat = "first";
    } else {
      fixture.failedTerminal = "first";
    }

    view.rerender(tree());

    const failure = within(first).getByRole("alert");
    expect(failure).toHaveTextContent(`Unable to display ${surface}.`);
    expect(within(first).getByRole("button", { name: "Move first" })).toBeEnabled();
    expect(within(first).getByRole("link", { name: "Open first full screen" })).toHaveAttribute(
      "href",
      "/c/first",
    );
    expect(within(first).getByRole("button", { name: "Remove first from grid" })).toBeEnabled();
    const survivor = surface === "chat" ? terminal : chat;
    expect(within(first).getByLabelText(surface === "chat" ? "Terminal input" : "Message")).toBe(
      survivor,
    );
    expect(survivor).toHaveValue(surface === "chat" ? "Terminal draft" : "Chat draft");
    expect(within(second).getByLabelText("Message")).toBe(neighborChat);
    expect(neighborChat).toHaveValue("Neighbor draft");
    expect(within(screen.getByTestId("workspace-first")).getByLabelText("File draft")).toBe(
      workspaceDraft,
    );
    expect(workspaceDraft).toHaveValue("Unsaved file");

    fixture.failedChat = "";
    fixture.failedTerminal = "";
    fireEvent.click(within(failure).getByRole("button", { name: "Try again" }));
    expect(within(first).queryByRole("alert")).toBeNull();
    expect(
      await within(first).findByLabelText(surface === "chat" ? "Message" : "Terminal input"),
    ).toBeInTheDocument();
    expect(survivor).toHaveValue(surface === "chat" ? "Terminal draft" : "Chat draft");
  },
);

it("cycles keyboard focus through cells and toggles the grid workspace from the keyboard", () => {
  fixture.transcriptField = true;
  fixture.labels = { "omnigent.ui": "terminal" };
  fixture.terminals = [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }];
  const layout = splitGrid(
    splitGrid("first", "first", "second", "right")!,
    "second",
    "third",
    "bottom",
  )!;
  render(
    <MemoryRouter>
      <TooltipProvider>
        <RearrangeableGrid grid={{ id: "cycle", layout }} />
      </TooltipProvider>
    </MemoryRouter>,
  );
  const cell = (name: string) => screen.getByRole("region", { name: new RegExp(`^${name}`) });
  // Clicking the switch also selects the third cell, so cycling starts there.
  fireEvent.click(within(cell("third")).getByRole("button", { name: "Terminal view" }));
  const next = () =>
    fireEvent.keyDown(window, {
      code: "BracketRight",
      ctrlKey: true,
      altKey: true,
      shiftKey: true,
    });

  next();
  expect(cell("first")).toHaveAttribute("data-active", "true");
  expect(within(cell("first")).getByRole("textbox", { name: "Message" })).toHaveFocus();
  next();
  expect(within(cell("second")).getByRole("textbox", { name: "Message" })).toHaveFocus();
  // A connected terminal claims focus itself; until then the cell holds it.
  next();
  expect(cell("third")).toHaveAttribute("data-active", "true");
  expect(within(cell("third")).getByLabelText("Terminal input")).toHaveAttribute(
    "data-active",
    "true",
  );
  expect(cell("third")).toHaveFocus();
  fireEvent.keyDown(window, { code: "BracketLeft", ctrlKey: true, altKey: true, shiftKey: true });
  expect(cell("second")).toHaveAttribute("data-active", "true");
  // A handled request must not pull focus back when the cell's view changes later.
  const outside = document.body.appendChild(document.createElement("button"));
  onTestFinished(() => outside.remove());
  outside.focus();
  fireEvent.keyDown(window, { code: "Backslash", ctrlKey: true, altKey: true });
  expect(outside).toHaveFocus();

  const toggle = screen.getByRole("button", { name: /grid workspace$/ });
  const label = toggle.getAttribute("aria-label");
  fireEvent.keyDown(window, { code: "BracketRight", ctrlKey: true, altKey: true });
  expect(toggle).not.toHaveAttribute("aria-label", label);
  fireEvent.keyDown(window, { code: "BracketRight", ctrlKey: true, altKey: true });
  expect(toggle).toHaveAttribute("aria-label", label);
});

it("focuses the cell itself when its composer is not ready", () => {
  fixture.composerDisabled = true;
  fixture.transcriptField = true;
  render(
    <MemoryRouter>
      <RearrangeableGrid
        grid={{ id: "not-ready", layout: splitGrid("first", "first", "second", "right")! }}
      />
    </MemoryRouter>,
  );
  fireEvent.keyDown(window, { code: "BracketRight", ctrlKey: true, altKey: true, shiftKey: true });
  expect(screen.getByRole("region", { name: "second (active)" })).toHaveFocus();
});

it("uses the terminal default and changes startup into a scoped resume action", async () => {
  localStorage.setItem("omnigent:default-transcript-view", "terminal");
  fixture.labels = { "omnigent.ui": "terminal" };
  fixture.terminalPending = true;
  const tree = () => (
    <MemoryRouter>
      <TooltipProvider>
        <RearrangeableGrid
          grid={{ id: "starting", layout: splitGrid("first", "first", "second", "right")! }}
        />
      </TooltipProvider>
    </MemoryRouter>
  );
  const rendered = render(tree());
  const first = screen.getByRole("region", { name: "first (active)" });
  expect(within(first).getByTestId("terminal-starting-up")).toBeVisible();
  expect(within(first).queryByRole("button", { name: "Resume session" })).toBeNull();
  fixture.terminalPending = false;
  rendered.rerender(tree());
  fireEvent.click(within(first).getByRole("button", { name: "Resume session" }));
  await waitFor(() => expect(retrySession).toHaveBeenCalledWith("first"));

  // Asleep, the cell's Resume joins the resume another surface already started.
  onTestFinished(resetSandboxResumes);
  rendered.unmount();
  fixture.livenessKind = "host_asleep";
  vi.mocked(retrySession)
    .mockClear()
    .mockReturnValueOnce(new Promise(() => {}));
  act(() => void resumeSandbox("first"));
  const attempt = useSandboxResumeStore.getState().bySession.first?.attempt;
  render(tree());
  const asleep = screen.getByRole("region", { name: "first (active)" });
  fireEvent.click(within(asleep).getByRole("button", { name: "Resume sandbox" }));
  await act(async () => {});
  expect(retrySession).toHaveBeenCalledExactlyOnceWith("first");
  expect(useSandboxResumeStore.getState().bySession.first).toMatchObject({
    phase: "requesting",
    attempt,
  });
  expect(within(asleep).getByText("Host for first (starting)")).toBeInTheDocument();
  expect(screen.getByText("Host for second")).toBeInTheDocument();
});

it("wakes an asleep cell's sandbox for its own file links, with the full-screen view's gates", async () => {
  onTestFinished(resetSandboxResumes);
  onTestFinished(() => conversationRegistry.clear());
  fixture.livenessKind = "host_asleep";
  fixture.sessionStatus = "idle";
  fixture.readOnlySessions = ["first"];
  // retrySession never resolves, so only this cell's action_required stage can end the resume.
  vi.mocked(retrySession)
    .mockClear()
    .mockReturnValueOnce(new Promise(() => {}));
  render(twoCellGrid());
  act(() => requestSandboxWake("first"));
  act(() => requestSandboxWake("second"));
  await waitFor(() => expect(retrySession).toHaveBeenCalledExactlyOnceWith("second"));
  expect(screen.getByText("Host for second (starting)")).toBeInTheDocument();
  // The read-only first cell doesn't wake.
  expect(screen.getByText("Host for first (status only)")).toBeInTheDocument();
  // A second view action joins the resume already on its way.
  act(() => requestSandboxWake("second"));
  expect(retrySession).toHaveBeenCalledOnce();

  // action_required on this cell's registry entry, not the open chat's, ends its resume.
  act(() =>
    conversationRegistry
      .acquire("second")
      .setState({ sandboxStatus: { stage: "action_required", details: "Approve it" } }),
  );
  expect(useSandboxResumeStore.getState().bySession.second).toBeUndefined();
  expect(screen.getByText("Host for second")).toBeInTheDocument();
});

it("keeps failed automatic recovery across grid view switches", async () => {
  fixture.labels = { "omnigent.ui": "terminal" };
  fixture.hostOnline = true;
  vi.mocked(retrySession).mockClear().mockRejectedValueOnce(new Error("Recovery unavailable"));
  render(
    <MemoryRouter>
      <TooltipProvider>
        <RearrangeableGrid
          grid={{ id: "recovery", layout: splitGrid("first", "first", "second", "right")! }}
        />
      </TooltipProvider>
    </MemoryRouter>,
  );
  const first = screen.getByRole("region", { name: "first (active)" });
  fireEvent.click(within(first).getByRole("button", { name: "Terminal view" }));
  const failure = await within(first).findByRole("alert");
  expect(failure).toHaveTextContent("Couldn't reconnect the terminal automatically.");
  fireEvent.click(within(first).getByRole("button", { name: "Chat view" }));
  fireEvent.click(within(first).getByRole("button", { name: "Terminal view" }));
  await act(async () => {});
  expect(within(first).getByRole("alert")).toBe(failure);
  expect(within(first).getByRole("button", { name: "Resume session" })).toBeEnabled();
  expect(retrySession).toHaveBeenCalledTimes(1);
});

it("shares one workspace, preserves per-session files and drafts, and persists grid width", () => {
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(1200);
  writeSessionWorkspaceState("first", { widthPx: 320, open: false });
  writeSessionWorkspaceState("second", { widthPx: 900, open: true });
  const grid = { id: "saved", layout: splitGrid("first", "first", "second", "right")! };
  const tree = (layout = grid.layout) => (
    <MemoryRouter>
      <RearrangeableGrid grid={{ ...grid, layout }} />
    </MemoryRouter>
  );
  const view = render(tree());
  const first = screen.getByRole("region", { name: "first (active)" });
  expect(within(first).queryByTestId("view-mode-toggle")).toBeNull();
  const second = screen.getByRole("region", { name: "second" });
  expect(within(first).queryByTestId("workspace-first")).not.toBeInTheDocument();
  fireEvent.click(within(first).getByText("Open citation"));
  let workspace = screen.getByRole("complementary", { name: "Workspace" });
  expect(workspace).toHaveAttribute("data-width", "480");
  const flyoutBoundary = first.closest<HTMLElement>("[data-flyout-boundary]");
  expect(flyoutBoundary).toBe(screen.getByTestId("session-grid"));
  expect(flyoutBoundary).not.toContainElement(workspace);
  expect(workspace).toHaveTextContent("notes.md7agent-first");
  expect(workspace).toHaveAttribute("data-end-line", "9");
  fireEvent.change(within(workspace).getByRole("textbox", { name: "File draft" }), {
    target: { value: "Unsaved edit" },
  });
  fireEvent.keyDown(within(workspace).getByRole("separator"), { key: "ArrowLeft" });
  expect(workspace).toHaveAttribute("data-width", "504");
  fireEvent.click(within(second).getByRole("textbox", { name: "Message" }));
  expect(first).toHaveAttribute("data-active", "false");
  expect(second).toHaveAttribute("data-active", "true");
  workspace = screen.getByRole("complementary", { name: "Workspace" });
  expect(workspace).toHaveAttribute("data-testid", "workspace-second");
  expect(workspace).toHaveAttribute("data-width", "504");
  expect(workspace).toHaveTextContent("No file");
  fireEvent.click(within(second).getByText("Open citation"));
  fireEvent.focus(within(first).getByRole("textbox", { name: "Message" }));
  workspace = screen.getByRole("complementary", { name: "Workspace" });
  expect(within(workspace).getByRole("textbox", { name: "File draft" })).toHaveValue(
    "Unsaved edit",
  );
  fireEvent.click(within(first).getByText("Block navigation"));
  fireEvent.click(within(workspace).getByText("Open other"));
  expect(workspace).toHaveTextContent("notes.md");
  fireEvent.click(second);
  workspace = screen.getByRole("complementary", { name: "Workspace" });
  fireEvent.click(within(workspace).getByText("Open other"));
  expect(workspace).toHaveTextContent("other.md");
  fireEvent.click(within(workspace).getByText("Maximize"));
  const gridContent = screen.getByTestId("session-grid").parentElement!;
  expect(gridContent).toHaveAttribute("inert");
  expect(gridContent).toContainElement(
    screen.getByRole("button", { name: "Collapse grid workspace" }),
  );
  fireEvent.click(within(workspace).getByText("Maximize"));
  expect(gridContent).not.toHaveAttribute("inert");
  fireEvent.click(screen.getByRole("button", { name: "Collapse grid workspace" }));
  expect(screen.queryByRole("complementary", { name: "Workspace" })).not.toBeInTheDocument();
  expect(gridContent).not.toHaveAttribute("inert");
  expect(readSessionWorkspaceState("first").widthPx).toBe(320);
  expect(readSessionWorkspaceState("second").widthPx).toBe(900);
  expect(readSessionWorkspaceState("grid:saved")).toEqual({ open: false, widthPx: 504 });
  view.unmount();
  render(tree());
  fireEvent.click(screen.getByRole("button", { name: "Expand grid workspace" }));
  expect(screen.getByRole("complementary", { name: "Workspace" })).toHaveAttribute(
    "data-width",
    "504",
  );
});

const CELL_MODELS = [
  { id: "opus", displayName: "Opus" },
  { id: "sonnet", displayName: "Sonnet" },
];

/** The named cell's model picker trigger. */
function cellModelTrigger(cellName: string) {
  return within(screen.getByRole("region", { name: new RegExp(`^${cellName}`) })).getByRole(
    "button",
    { name: "Configure session" },
  );
}

/** Opens the named cell's model list with the keyboard, as in the composer. */
function openCellModelList(cellName: string) {
  fireEvent.keyDown(cellModelTrigger(cellName), { key: "ArrowDown" });
  fireEvent.click(screen.getByTestId("composer-agent-edit"));
}

it("shows each cell's own model, not the active conversation's", () => {
  const initialChatState = useChatStore.getState();
  onTestFinished(() => useChatStore.setState(initialChatState, true));
  useChatStore.setState({ conversationId: "active", llmModel: "opus" });
  const view = renderClaudeCells();
  act(() => {
    conversationRegistry.acquire("first").setState({ codexModelOptions: CELL_MODELS });
    conversationRegistry
      .acquire("second")
      .setState({ llmModel: "sonnet", codexModelOptions: CELL_MODELS });
  });
  expect(
    within(screen.getByRole("region", { name: "second" })).getByTestId("composer-config-gear"),
  ).toHaveTextContent("Sonnet");
  expect(
    within(screen.getByRole("region", { name: /^first/ })).getByTestId("composer-config-gear"),
  ).not.toHaveTextContent(/opus/i);
  view.unmount();
});

it("writes a cell's model pick to its own session, and leaves the other cell's picker free", async () => {
  const view = renderClaudeCells();
  act(() => {
    for (const id of ["first", "second"])
      conversationRegistry.acquire(id).setState({ codexModelOptions: CELL_MODELS });
  });
  // The first cell's switch stays in flight; the second cell's picker must still work.
  vi.mocked(updateSession).mockReturnValueOnce(new Promise<never>(() => {}));
  openCellModelList("first");
  fireEvent.click(screen.getByTestId("composer-agent-model-opus"));
  await waitFor(() =>
    expect(updateSession).toHaveBeenCalledWith("first", { modelOverride: "opus" }),
  );
  expect(cellModelTrigger("first")).toBeDisabled();
  openCellModelList("second");
  fireEvent.click(screen.getByTestId("composer-agent-model-sonnet"));
  await waitFor(() =>
    expect(updateSession).toHaveBeenCalledWith("second", { modelOverride: "sonnet" }),
  );
  expect(updateSession).toHaveBeenCalledTimes(2);
  view.unmount();
});

it("keeps each cell's picker inert for a read-only viewer and while its session is unreachable", () => {
  // The composer is hidden from a viewer who can't edit in production; this checks the picker's own gate.
  fixture.readOnlySessions = ["first"];
  const view = renderClaudeCells();
  expect(cellModelTrigger("first")).toHaveAttribute("aria-disabled", "true");
  expect(cellModelTrigger("second")).toHaveAttribute("aria-disabled", "false");
  fireEvent.keyDown(cellModelTrigger("first"), { key: "ArrowDown" });
  expect(screen.queryByTestId("composer-agent-edit")).not.toBeInTheDocument();
  fixture.livenessKind = "host_offline";
  view.rerender(twoCellGrid());
  expect(cellModelTrigger("second")).toHaveAttribute("aria-disabled", "true");
  fireEvent.keyDown(cellModelTrigger("second"), { key: "ArrowDown" });
  expect(screen.queryByTestId("composer-agent-edit")).not.toBeInTheDocument();
  expect(updateSession).not.toHaveBeenCalled();
  view.unmount();
});

it("keeps a Claude Code sub-agent child's picker disabled, with no PATCH, even with configured inference", () => {
  fixture.labels = { "omnigent.wrapper": "claude-code-native-ui-subagent" };
  fixture.inferenceConfigured = true;
  for (const id of ["first", "second"])
    conversationRegistry.acquire(id).setState({ codexModelOptions: CELL_MODELS });
  onTestFinished(() => conversationRegistry.clear());
  vi.mocked(updateSession).mockClear();
  const view = render(twoCellGrid());
  // Editable and reachable, with models offered: only the read-only sub-agent gate disables it.
  expect(cellModelTrigger("second")).toHaveAttribute("aria-disabled", "true");
  fireEvent.keyDown(cellModelTrigger("second"), { key: "ArrowDown" });
  expect(screen.queryByTestId("composer-agent-edit")).not.toBeInTheDocument();
  expect(updateSession).not.toHaveBeenCalled();
  view.unmount();
});

it("shows each cell's sidebar as tabs with the flag on, routing its links there", async () => {
  tabsRouting.enabled = true;
  tabsRouting.routes = [];
  tabsRouting.hosts = [];
  vi.mocked(selectPullRequestInPanel).mockClear();
  onTestFinished(() => {
    tabsRouting.enabled = false;
    // Later cases assert this reveal was never asked for their cells.
    vi.mocked(revealFolderInFilesPanel).mockClear();
  });
  render(twoCellGrid());

  expect(screen.queryByTestId("workspace-first")).toBeNull();
  expect(screen.getByTestId("tabs-first")).toBeInTheDocument();
  // Only the selected cell binds Back and Forward.
  const latest = (id: string) =>
    tabsRouting.hosts.filter((host) => host.conversationId === id).at(-1);
  expect(latest("first")?.bindsHistory).toBe(true);
  expect(latest("second")?.bindsHistory).toBe(false);

  const first = within(screen.getByRole("region", { name: "first (active)" }));
  fireEvent.click(first.getByText("Open citation"));
  fireEvent.click(first.getByText("Open PR"));
  fireEvent.click(first.getByText("Open folder"));
  // A shell the tabs ask for opens in the cell's own tabs.
  act(() => latest("first")!.openTerminalTab!("terminal:t1"));
  await waitFor(() =>
    expect(tabsRouting.routes).toEqual([
      ["openWorkspaceFileLink", "first", "notes.md", { line: 7, endLine: 9 }, "user"],
      ["showWorkspacePullRequests", "first", { kind: "pull", url: LINKED_PR, overview: true }],
      ["openWorkspacePage", "first", "files"],
      ["openWorkspaceTerminal", "first", "terminal:t1"],
    ]),
  );
  expect(selectPullRequestInPanel).not.toHaveBeenCalled();
});
