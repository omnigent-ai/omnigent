import type * as UseChildSessionsModule from "@/hooks/useChildSessions";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import {
  BookOpenIcon,
  BotIcon,
  Code2Icon,
  CompassIcon,
  FileTextIcon,
  FlaskConicalIcon,
  ScanSearchIcon,
  SearchIcon,
} from "lucide-react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type ChildSessionInfo,
  childSessionsQueryKey,
  useChildSessions,
} from "@/hooks/useChildSessions";
import { useSession } from "@/hooks/useSession";
import type * as UseSessionDescendantsModule from "@/hooks/useSessionDescendants";
import { useSubAgentParents } from "@/hooks/useSessionDescendants";
import { setOmnigentHostConfig } from "@/lib/host";
import type { Session } from "@/lib/types";
import { writeOpenSubagentsInPanel } from "@/lib/subagentPanelPreferences";
import type * as UseAgentCostsModule from "@/hooks/useAgentCosts";
import type { AgentCosts } from "@/hooks/useAgentCosts";
import { SubagentPanelOpenerContext } from "./subagentPanelOpener";
import { iconForAgentType, SubagentsPanel } from "./SubagentsPanel";

vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  // Keep the real module (MAX_TREE_DEPTH and friends) — only the
  // hook itself is replaced.
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: vi.fn(),
}));

// The tree listing's "rows with sub-agents"; tests set what it returns.
vi.mock("@/hooks/useSessionDescendants", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionDescendantsModule>()),
  useSubAgentParents: vi.fn(),
}));

// The page shares one viewport observer, built on first use, so a controllable one is
// installed before any row mounts. Nothing is near the viewport until a test says so.
const viewport = vi.hoisted(() => {
  const observers = new Set<IntersectionObserverCallback>();
  class Viewport {
    constructor(callback: IntersectionObserverCallback) {
      observers.add(callback);
    }
    observe() {}
    unobserve() {}
    disconnect() {}
    takeRecords() {
      return [];
    }
    root = null;
    rootMargin = "";
    thresholds = [];
  }
  globalThis.IntersectionObserver = Viewport as unknown as typeof IntersectionObserver;
  return {
    near(target: Element) {
      const entry = { target, isIntersecting: true } as IntersectionObserverEntry;
      for (const observer of observers) observer([entry], {} as IntersectionObserver);
    },
  };
});

// The panel reads costs through this hook; tests set what it returns.
const agentCosts = vi.hoisted(() => ({ current: undefined as AgentCosts | undefined }));
vi.mock("@/hooks/useAgentCosts", async (importOriginal) => ({
  ...(await importOriginal<typeof UseAgentCostsModule>()),
  useAgentCosts: () => ({ data: agentCosts.current }),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: vi.fn(),
}));

// Stub the brand logos with plain SVGs so jsdom doesn't have to resolve
// @lobehub/ui's runtime tooltip imports. The assertions prove which icon
// the row selected, independent of the real glyph internals.
vi.mock("@/components/icons/ClaudeIcon", () => ({
  ClaudeIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="claude" />,
}));
vi.mock("@/components/icons/CodexIcon", () => ({
  CodexIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="codex" />,
}));
vi.mock("@/components/icons/OpenCodeIcon", () => ({
  OpenCodeIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="opencode" />,
}));
vi.mock("@/components/icons/KiroIcon", () => ({
  KiroIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="kiro" />,
}));
// Same marker treatment for the local pi glyph so selection assertions stay uniform.
vi.mock("@/components/icons/PiIcon", () => ({
  PiIcon: (props: Record<string, unknown>) => <svg {...props} data-icon="pi" />,
}));
// Brand icon modules are stubbed below; generic sub-agents use Lucide's bot.
const useChildSessionsMock = vi.mocked(useChildSessions);
const useSubAgentParentsMock = vi.mocked(useSubAgentParents);
const useSessionMock = vi.mocked(useSession);

interface RenderOptions {
  /** The conversation in main — used only for active-row highlighting. */
  conversationId?: string;
  /** The root id whose children populate the list. */
  rootSessionId?: string;
}

function renderPanel({
  conversationId = "conv_parent",
  rootSessionId = "conv_parent",
  initialEntries,
}: RenderOptions & { initialEntries?: string[] } = {}) {
  return render(
    <MemoryRouter initialEntries={initialEntries}>
      <SubagentsPanel conversationId={conversationId} rootSessionId={rootSessionId} />
    </MemoryRouter>,
  );
}

/** Build a full ChildSessionInfo, defaulting the fields a given test
 *  doesn't care about so each case states only what it exercises. */
function childInfo(overrides: Partial<ChildSessionInfo> & { id: string }): ChildSessionInfo {
  return {
    title: null,
    task_summary: null,
    tool: null,
    session_name: null,
    current_task_status: null,
    busy: false,
    last_message_preview: null,
    pending_elicitations_count: 0,
    ...overrides,
  };
}

/** Look up a rendered child row by its session id. */
function childRow(container: HTMLElement, childId: string): HTMLElement {
  const el = container.querySelector<HTMLElement>(`[data-child-session-id="${childId}"]`);
  if (!el) throw new Error(`subagent row ${childId} not rendered`);
  return el;
}

function collapseToggleFor(container: HTMLElement, childId: string): HTMLElement {
  const row = childRow(container, childId);
  const toggle = row
    .closest("li")
    ?.querySelector<HTMLElement>('[data-testid="subagent-collapse-toggle"]');
  if (!toggle) throw new Error(`collapse toggle for ${childId} not rendered`);
  return toggle;
}

/** Point useChildSessions at an id-keyed tree of children. The panel
 *  fetches a list per rendered row (the tree levels), so ids absent
 *  from the map — every leaf the recursive rows probe — get no
 *  children, mirroring the real hook's empty default. */
function mockChildTree(tree: Record<string, ChildSessionInfo[]>) {
  useChildSessionsMock.mockImplementation((id) => ({
    children: id !== null ? (tree[id] ?? []) : [],
    isLoading: false,
    error: null,
  }));
}

/** Agent-type → category-icon expectations. Order-sensitive cases (review
 *  before code, test before code) guard the substring precedence. */
const ICON_CASES: [string | null, ReturnType<typeof iconForAgentType>][] = [
  ["Explore", SearchIcon],
  ["deep-researcher", BookOpenIcon],
  ["planner", CompassIcon],
  ["architect", CompassIcon],
  ["code-reviewer", ScanSearchIcon],
  ["pr-test-analyzer", FlaskConicalIcon],
  ["frontend_engineer", Code2Icon],
  // Both halves of the doc/writ branch, so neither sub-condition can be
  // dropped without a test failing.
  ["documentation", FileTextIcon],
  ["technical-writer", FileTextIcon],
  ["general-purpose", BotIcon],
  [null, BotIcon],
];

const ROOT_SESSION: Session = {
  id: "conv_root",
  agentId: "ag_root",
  agentName: null,
  runnerId: null,
  status: "idle",
  createdAt: 0,
  title: null,
  labels: {},
  items: [],
  pendingElicitations: [],
  permissionLevel: 4,
  parentSessionId: null,
  subAgentName: null,
  kind: "default",
};

beforeEach(() => {
  agentCosts.current = undefined;
  useChildSessionsMock.mockReset();
  useSubAgentParentsMock.mockReset();
  useSubAgentParentsMock.mockReturnValue({ ids: new Set(), incomplete: false });
  useSessionMock.mockReset();
  // Default: parent's status is idle. Tests override per-case.
  useSessionMock.mockReturnValue({ session: ROOT_SESSION, isLoading: false, error: null });
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  setOmnigentHostConfig({});
});

function CurrentPath() {
  return <output data-testid="current-path">{useLocation().pathname}</output>;
}

describe("SubagentsPanel", () => {
  it("shows each agent's cost, marking estimates, and omits unknown costs", () => {
    mockChildTree({
      conv_parent: [childInfo({ id: "conv_a" }), childInfo({ id: "conv_b" })],
      conv_a: [childInfo({ id: "conv_c" })],
    });
    agentCosts.current = new Map([
      ["conv_parent", { costUsd: 1.5, estimated: false }],
      ["conv_a", { costUsd: 0.4, estimated: false }],
      ["conv_b", { costUsd: null, estimated: false }],
      ["conv_c", { costUsd: 0.25, estimated: true }],
    ]);
    const { container } = renderPanel();

    const costOf = (element: Element | null) =>
      element?.querySelector('[data-testid="subagent-cost"]')?.textContent ?? null;
    expect(costOf(screen.getByTestId("subagent-main-row"))).toBe("$1.50");
    expect(costOf(childRow(container, "conv_a"))).toBe("$0.40");
    expect(costOf(childRow(container, "conv_b"))).toBeNull();
    expect(costOf(childRow(container, "conv_c"))).toBe("~$0.25");
  });

  it("always renders a 'main' row linking to the root session", () => {
    // No children at all — the panel still shows the main link so
    // the user always has a path back to the parent.
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });

    renderPanel({ rootSessionId: "conv_root" });

    const heading = screen.getByRole("heading", { name: "Agents" });
    expect(heading).toHaveClass("pl-1", "font-medium", "text-ui");
    expect(heading.parentElement).toHaveClass("h-11");
    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveAttribute("href", "/c/conv_root");
    expect(main).toHaveAttribute("data-root-session-id", "conv_root");
    expect(main).toHaveTextContent(/main/i);
    expect(within(main).getByTestId("subagent-main-harness-icon")).toHaveClass(
      "size-8",
      "rounded-xl",
      "border",
    );
    expect(screen.queryByTestId("subagent-row")).toBeNull();
  });

  it("labels the main row with the root agent's name when available", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: "deep-researcher",
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
        kind: "default",
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveTextContent("deep-researcher");
    expect(main).not.toHaveTextContent(/\bmain\b/);
  });

  it("labels native-wrapper main rows with the product name, not the YAML agent name", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: "claude-native-ui",
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveTextContent("Claude Code");
    expect(main).not.toHaveTextContent("claude-native-ui");
    expect(main.querySelector('[data-harness-icon="claude"]')).toHaveClass("size-5");
  });

  it("labels Pi native-wrapper main rows with the product name", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: "pi-native-ui",
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: { "omnigent.wrapper": "pi-native-ui" },
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveTextContent("Pi");
    expect(main).not.toHaveTextContent("pi-native-ui");
  });

  it("shows the root's latest message as the main-row preview", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {},
        items: [
          {
            id: "i1",
            type: "message",
            response_id: "r1",
            status: "completed",
            data: {
              role: "assistant",
              content: [{ type: "output_text", text: "Hello! How can I help you today?" }],
            },
          },
          // A trailing tool call after the message — the preview must skip it
          // and surface the latest *message* text, not the call structure.
          {
            id: "i2",
            type: "function_call",
            response_id: "r1",
            status: "completed",
            data: { name: "sys_os_read", arguments: "{}", call_id: "c1" },
          },
        ],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    expect(screen.getByTestId("subagent-main-preview")).toHaveTextContent(
      "Hello! How can I help you today?",
    );
  });

  it("omits the main-row preview when the root has no message yet", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    // Default useSession mock (beforeEach) returns items: [] — nothing to preview.
    renderPanel({ rootSessionId: "conv_root" });
    expect(screen.queryByTestId("subagent-main-preview")).toBeNull();
  });

  const AGENT_KIND_CASES: {
    name: string;
    labels: Record<string, string>;
    agentName?: string | null;
    expectedKind: string;
  }[] = [
    {
      name: "claude-native wrapper → claude-native marker",
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
      expectedKind: "claude-native",
    },
    {
      name: "codex-native wrapper → codex-native marker",
      labels: { "omnigent.wrapper": "codex-native-ui" },
      expectedKind: "codex-native",
    },
    {
      name: "opencode-native wrapper → opencode-native marker",
      labels: { "omnigent.wrapper": "opencode-native-ui" },
      expectedKind: "opencode-native",
    },
    {
      name: "pi-native wrapper → pi-native marker",
      labels: { "omnigent.wrapper": "pi-native-ui" },
      expectedKind: "pi-native",
    },
    {
      name: "nessie agent → nessie marker",
      labels: {},
      agentName: "nessie",
      expectedKind: "nessie",
    },
    {
      name: "no wrapper label → generic agent marker",
      labels: {},
      expectedKind: "agent",
    },
    {
      name: "different wrapper label → generic agent marker",
      labels: { "omnigent.wrapper": "some-other-wrapper" },
      expectedKind: "agent",
    },
  ];

  it.each(AGENT_KIND_CASES)(
    "stamps the main row's data-agent-kind from the parent session's wrapper label / agent name ($name)",
    ({ labels, agentName, expectedKind }) => {
      // The leading icon on the main row swaps between Claude, nessie,
      // and generic based on the parent session's `omnigent.wrapper`
      // label (claude-native) and `agentName` (nessie). We assert via
      // the row's data-agent-kind attribute (set alongside the icon
      // swap) so the test isn't coupled to the SVG internals.
      //
      // Failure of this assertion would mean either the wrapper-
      // label probe drifted from the canonical "claude-code-native-ui"
      // value (matched in Sidebar.tsx and TerminalFirstContext.tsx),
      // or the icon-swap branch on `MainRow` regressed.
      useChildSessionsMock.mockReturnValue({
        children: [],
        isLoading: false,
        error: null,
      });
      useSessionMock.mockReturnValue({
        session: {
          id: "conv_root",
          agentId: "ag_root",
          agentName: agentName ?? null,
          runnerId: null,
          status: "idle",
          createdAt: 0,
          title: null,
          labels,
          items: [],
          pendingElicitations: [],
          permissionLevel: 4,
          parentSessionId: null,
          subAgentName: null,
          kind: "default",
        },
        isLoading: false,
        error: null,
      });

      renderPanel({ rootSessionId: "conv_root" });

      const row = screen.getByTestId("subagent-main-row");
      expect(row).toHaveAttribute("data-agent-kind", expectedKind);
    },
  );

  it("renders a loading state when the initial fetch is in flight", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: true, error: null });

    renderPanel();

    expect(screen.getByText(/Loading/i)).toBeInTheDocument();
  });

  it("renders an error state when the fetch fails with no cached data", () => {
    useChildSessionsMock.mockReturnValue({
      children: [],
      isLoading: false,
      error: new Error("network down"),
    });

    renderPanel();

    expect(screen.getByText(/Failed to load agents/i)).toBeInTheDocument();
  });

  it("renders one row per child session below 'main' and links to each", () => {
    mockChildTree({
      conv_parent: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "conv_child_b",
          title: "frontend_engineer:rail",
          task_summary: null,
          tool: "frontend_engineer",
          session_name: "rail",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: "Inspecting the rail layout",
          pending_elicitations_count: 0,
        },
      ],
    });

    renderPanel();

    // main row first.
    expect(screen.getByTestId("subagent-main-row")).toBeInTheDocument();
    const rows = screen.getAllByTestId("subagent-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveAttribute("href", "/c/conv_child_a");
    expect(rows[1]).toHaveAttribute("href", "/c/conv_child_b");
    // Status-word display (which states show a word vs. a bare dot) is owned
    // by the dedicated "shows the status word only for notable states" test.
  });

  it.each([
    [true, "/c/conv_parent"],
    [false, "/c/conv_child_a"],
  ])("with the panel setting %s, a child-row click lands on %s", (enabled, pathname) => {
    writeOpenSubagentsInPanel(enabled);
    mockChildTree({ conv_parent: [childInfo({ id: "conv_child_a", title: "researcher:auth" })] });
    const opener = vi.fn(() => true);
    render(
      <MemoryRouter initialEntries={["/c/conv_parent"]}>
        <SubagentPanelOpenerContext.Provider value={opener}>
          <SubagentsPanel conversationId="conv_parent" rootSessionId="conv_parent" />
        </SubagentPanelOpenerContext.Provider>
        <CurrentPath />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByTestId("subagent-row"));

    expect(screen.getByTestId("current-path")).toHaveTextContent(pathname);
    if (enabled) expect(opener).toHaveBeenCalledWith("conv_child_a");
    else expect(opener).not.toHaveBeenCalled();
  });

  it("uses spawned task titles as the primary child-row labels", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_child",
          title: "codex:auth-refactor",
          task_summary: null,
          tool: "codex",
          session_name: "auth-refactor",
        }),
        childInfo({
          id: "conv_title_only",
          title: "codex:fix-sse-error",
          task_summary: null,
          tool: "codex",
          session_name: null,
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const row = childRow(container, "conv_child");
    expect(within(row).getByText("auth-refactor")).toBeInTheDocument();
    expect(within(row).queryByText("codex")).toBeNull();
    const titleOnlyRow = childRow(container, "conv_title_only");
    expect(within(titleOnlyRow).getByText("fix-sse-error")).toBeInTheDocument();
    expect(within(titleOnlyRow).queryByText("codex")).toBeNull();
  });

  it("keeps native Codex collaborator rows labeled by nickname instead of thread id", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_child",
          title: "codex-native-ui-subagent:thread_child_alpha",
          task_summary: null,
          tool: "auth-auditor",
          session_name: "thread_child_alpha",
          labels: { "omnigent.wrapper": "codex-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const row = childRow(container, "conv_child");
    expect(within(row).getByText("auth-auditor")).toBeInTheDocument();
    expect(within(row).queryByText("thread_child_alpha")).toBeNull();
  });

  it("labels native Antigravity sub-agent rows by role instead of cascade id", () => {
    // The server titles an agy child ``"<role>:<cascade id>"``, so the rail's
    // first-colon split lands the role in ``tool`` and the UUID in
    // ``session_name``. Without the wrapper registered as a native sub-agent
    // the row took the generic path and rendered that UUID.
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_child",
          title: "App Router Reviewer:1eca7625-9d2f-4c6b-8a31-7f5e2c0d4b8a",
          tool: "App Router Reviewer",
          session_name: "1eca7625-9d2f-4c6b-8a31-7f5e2c0d4b8a",
          labels: { "omnigent.wrapper": "antigravity-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const row = childRow(container, "conv_child");
    expect(within(row).getByText("App Router Reviewer")).toBeInTheDocument();
    expect(within(row).queryByText("1eca7625-9d2f-4c6b-8a31-7f5e2c0d4b8a")).toBeNull();
  });

  it("uses native logos for Claude Code, Codex, OpenCode, and Kiro child rows", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_codex",
          title: "codex:auth-refactor",
          task_summary: null,
          tool: "codex",
          session_name: "auth-refactor",
          labels: { "omnigent.wrapper": "codex-native-ui" },
        }),
        childInfo({
          id: "conv_opencode",
          title: "opencode:port-auth-refactor",
          task_summary: null,
          tool: "opencode",
          session_name: "port-auth-refactor",
          labels: { "omnigent.wrapper": "opencode-native-ui" },
        }),
        childInfo({
          id: "conv_claude",
          title: "claude_code:review-auth-refactor",
          task_summary: null,
          tool: "claude_code",
          session_name: "review-auth-refactor",
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
        childInfo({
          id: "conv_kiro",
          title: "kiro:harden-auth",
          task_summary: null,
          tool: "kiro",
          session_name: "harden-auth",
          labels: { "omnigent.wrapper": "kiro-native-ui" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const codexRow = childRow(container, "conv_codex");
    expect(codexRow.querySelector('[data-harness-icon="codex"]')).not.toBeNull();
    expect(codexRow.querySelector(".lucide-code-2")).toBeNull();

    const opencodeRow = childRow(container, "conv_opencode");
    expect(opencodeRow.querySelector('[data-harness-icon="opencode"]')).not.toBeNull();
    expect(opencodeRow.querySelector(".lucide-code-2")).toBeNull();

    const claudeRow = childRow(container, "conv_claude");
    expect(claudeRow.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
    expect(claudeRow.querySelector(".lucide-code-2")).toBeNull();

    // Kiro renders its own glyph now, not the borrowed Cursor mark (#1137).
    const kiroRow = childRow(container, "conv_kiro");
    expect(kiroRow.querySelector('[data-harness-icon="kiro"]')).not.toBeNull();
  });

  it("gives native sub-agent children their harness logo, keeping the nickname as the label", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_claude_explore",
          title: "Explore:find-the-bug",
          tool: "Explore",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
        childInfo({
          id: "conv_codex_researcher",
          title: "codex-native-ui-subagent:thread-1",
          tool: "Archimedes",
          labels: {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.agent_role": "researcher",
          },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const claudeRow = childRow(container, "conv_claude_explore");
    expect(claudeRow.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
    expect(claudeRow.querySelector(".lucide-search")).toBeNull();

    const codexRow = childRow(container, "conv_codex_researcher");
    expect(codexRow).toHaveTextContent("Archimedes");
    expect(codexRow.querySelector('[data-harness-icon="codex"]')).not.toBeNull();
    expect(codexRow.querySelector(".lucide-bot")).toBeNull();
    expect(codexRow.querySelector(".lucide-book-open")).toBeNull();
  });

  it("does not infer native logos from child title or tool names alone", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_custom",
          title: "codex:custom-review",
          task_summary: null,
          tool: "codex",
          session_name: "custom-review",
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const row = childRow(container, "conv_custom");
    expect(row.querySelector('[data-harness-icon="codex"]')).toBeNull();
    expect(row.querySelector('[data-testid="subagent-agent-avatar"] svg')).not.toBeNull();
  });

  it("uses the pi glyph for pi child rows, matched by exact tool name", () => {
    mockChildTree({
      conv_root: [
        // Scaffold pi worker: no wrapper label by design, so the spawn
        // title's agent-type head ("pi", surfaced as tool) is the signal.
        childInfo({
          id: "conv_pi",
          title: "pi:review-auth",
          task_summary: null,
          tool: "pi",
          session_name: "review-auth",
        }),
        // Near-miss agent name containing "pi" — must stay generic.
        childInfo({
          id: "conv_pipeline",
          title: "pipeline:build",
          task_summary: null,
          tool: "pipeline",
          session_name: "build",
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    // The pi glyph proves the row matched the scaffold child by agent name;
    // a generic bot icon here means the pi branch was dropped or mis-keyed.
    const piRow = childRow(container, "conv_pi");
    expect(piRow.querySelector('[data-harness-icon="pi"]')).not.toBeNull();

    // A substring match (e.g. tool.includes("pi")) would wrongly brand this
    // row; it must fall back to the generic bot icon.
    const pipelineRow = childRow(container, "conv_pipeline");
    expect(pipelineRow.querySelector('[data-harness-icon="pi"]')).toBeNull();
    expect(pipelineRow.querySelector(".lucide-bot")).not.toBeNull();
  });

  it("native wrapper labels outrank the pi tool-name match", () => {
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_native_pi",
          title: "pi:port-fix",
          task_summary: null,
          tool: "pi",
          session_name: "port-fix",
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    // The wrapper label is authoritative identity: a native child keeps its
    // native glyph even when its tool name collides with "pi".
    const row = childRow(container, "conv_native_pi");
    expect(row.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
    expect(row.querySelector('[data-harness-icon="pi"]')).toBeNull();
  });

  it("fetches child sessions without polling (push-driven via watch-set)", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });

    renderPanel({ rootSessionId: "conv_root" });

    expect(useChildSessionsMock).toHaveBeenCalledWith("conv_root");
    expect(useChildSessionsMock).not.toHaveBeenCalledWith("conv_root", expect.any(Number));
  });

  /**
   * The panel on the real hooks against a fake server holding `tree` (each session's
   * sub-agents). `listing` answers the tree listing: every descendant with its depth and
   * parent, or an HTTP status that fails it.
   */
  async function renderOnServer(tree: Record<string, string[]>, listing: "tree" | number) {
    const actual = await vi.importActual<typeof UseChildSessionsModule>("@/hooks/useChildSessions");
    useChildSessionsMock.mockImplementation(actual.useChildSessions);
    const descendants = await vi.importActual<typeof UseSessionDescendantsModule>(
      "@/hooks/useSessionDescendants",
    );
    useSubAgentParentsMock.mockImplementation(descendants.useSubAgentParents);
    const requested: string[] = [];
    vi.stubGlobal("fetch", async (url: string) => {
      requested.push(url);
      const sessionId = url.split("/")[3];
      const rows = (parentId: string, depth: number): object[] =>
        (tree[parentId] ?? []).flatMap((id) => [
          { id, busy: false, depth, parent_session_id: parentId },
          ...rows(id, depth + 1),
        ]);
      if (!url.includes("descendants=true")) {
        const data = (tree[sessionId] ?? []).map((id) => ({ id, busy: false }));
        return new Response(JSON.stringify({ object: "list", data }));
      }
      if (listing !== "tree") return new Response("{}", { status: listing });
      // Breadth-first, as the server lists a tree.
      const data = rows(sessionId, 1).sort((a, b) => (a as Row).depth - (b as Row).depth);
      return new Response(JSON.stringify({ object: "list", data }));
    });
    const view = render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <SubagentsPanel conversationId="conv_root" rootSessionId="conv_root" />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    return { ...view, requested };
  }
  interface Row {
    depth: number;
  }
  const C1_LIST = "/v1/sessions/c1/child_sessions";

  it("draws nested sub-agents from one tree listing, without asking the rows that have none", async () => {
    // Only the rows the tree listing shows with sub-agents request their own list.
    try {
      const { container, requested } = await renderOnServer(
        { conv_root: ["c1", "c2"], c2: ["g1"] },
        "tree",
      );

      await waitFor(() => childRow(container, "g1"));
      expect(requested.filter((url) => url.includes("descendants=true"))).toHaveLength(1);
      expect(requested).not.toContain(C1_LIST);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("asks a row a failed tree listing left out once the row nears the viewport", async () => {
    // Without the listing, neither a request per row nor hiding the sub-agents of
    // the rows a person scrolls to is acceptable.
    try {
      const { container, requested } = await renderOnServer({ conv_root: ["c1"], c1: ["g1"] }, 500);
      await waitFor(() => childRow(container, "c1"));
      await waitFor(() => expect(requested.join(" ")).toContain("descendants=true"));
      await act(async () => {});
      expect(requested).not.toContain(C1_LIST);

      act(() => viewport.near(childRow(container, "c1").closest("li") as HTMLElement));

      await waitFor(() => childRow(container, "g1"));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("polls every child list at a host-supplied interval", async () => {
    // A host value is the only way the tree polls, so its next poll shows a
    // sub-agent spawned since, under a row that had none, whose push was missed.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    setOmnigentHostConfig({ pollIntervals: { childSessions: 30 } });
    const actual = await vi.importActual<typeof UseChildSessionsModule>("@/hooks/useChildSessions");
    useChildSessionsMock.mockImplementation(actual.useChildSessions);
    const tree = await vi.importActual<typeof UseSessionDescendantsModule>(
      "@/hooks/useSessionDescendants",
    );
    useSubAgentParentsMock.mockImplementation(tree.useSubAgentParents);
    const client = new QueryClient();
    client.setQueryData(childSessionsQueryKey("conv_root"), [childInfo({ id: "c1" })]);
    // Each read answers with the server's current children.
    const lists: Record<string, string[]> = { conv_root: ["c1"] };
    vi.stubGlobal("fetch", async (url: string) => {
      const data = (lists[url.split("/")[3]] ?? []).map((id) => ({ id, busy: false }));
      return new Response(JSON.stringify({ object: "list", data }));
    });
    try {
      const { container } = render(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <SubagentsPanel conversationId="conv_root" rootSessionId="conv_root" />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      await waitFor(() => childRow(container, "c1"));
      expect(useChildSessionsMock).toHaveBeenCalledWith("conv_root", 30_000);
      expect(useChildSessionsMock).not.toHaveBeenCalledWith("conv_root");
      await act(async () => vi.advanceTimersByTimeAsync(1_000));
      expect(container.querySelector('[data-child-session-id="g1"]')).toBeNull();

      lists.c1 = ["g1"];
      await act(async () => vi.advanceTimersByTimeAsync(30_000));
      await waitFor(() => childRow(container, "g1"));
    } finally {
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });

  it("highlights the main row when conversationId === rootSessionId (on the parent)", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });

    renderPanel({ conversationId: "conv_root", rootSessionId: "conv_root" });

    // Split-and-contain rather than regex so we don't false-match
    // ``hover:bg-accent/60`` on the inactive base style.
    expect(screen.getByTestId("subagent-main-row").className.split(/\s+/)).toContain("bg-accent");
  });

  it("highlights the matching child row when viewing a sibling", () => {
    mockChildTree({
      conv_root: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "conv_child_b",
          title: "frontend_engineer:rail",
          task_summary: null,
          tool: "frontend_engineer",
          session_name: "rail",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    });

    // User is viewing child_a; the rail still keys off the root so
    // we see both siblings, with child_a highlighted.
    renderPanel({ conversationId: "conv_child_a", rootSessionId: "conv_root" });

    expect(screen.getByTestId("subagent-main-row").className.split(/\s+/)).not.toContain(
      "bg-accent",
    );
    const rows = screen.getAllByTestId("subagent-row");
    expect(rows[0].className.split(/\s+/)).toContain("bg-accent");
    expect(rows[1].className.split(/\s+/)).not.toContain("bg-accent");
  });

  it("renders a destructive status avatar for a failed child", () => {
    mockChildTree({
      conv_parent: [
        {
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "failed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
    });

    renderPanel();

    const row = screen.getByTestId("subagent-row");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(row).not.toHaveTextContent(/Failed/);
    expect(avatar).toHaveAttribute("aria-label", "Failed");
    expect(avatar).toHaveAttribute("data-activity", "failed");
    expect(avatar).toHaveClass("bg-destructive/10", "text-destructive");
    expect(avatar.querySelector(".lucide-circle-alert")).not.toBeNull();
  });

  it("renders a child with last_task_error as failed and exposes the error detail", () => {
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          last_task_error: {
            code: "required_terminal_exited",
            message:
              "\nRequired terminal exited unexpectedly; the session runtime is no longer available.\ncommand: worker-cli",
          },
        }),
      ],
    });

    const { container } = renderPanel();

    const row = childRow(container, "conv_child");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(row).not.toHaveTextContent(/Failed/);
    expect(avatar).toHaveAttribute(
      "aria-label",
      "Failed: Required terminal exited unexpectedly; the session runtime is no longer available.",
    );
  });

  it.each([
    ["runner_disconnected", "Runner disconnected unexpectedly."],
    ["runner_failed_to_start", "runner exited before the first turn"],
  ])("renders a neutral disconnected avatar for the runner-disconnect code %s", (code, message) => {
    // Option B: a runner that merely disconnected/exited is NOT a task
    // failure. The child summary still collapses to current_task_status
    // "failed", but last_task_error.code carries the disconnect cause, so
    // the row must branch to the quiet disconnected dot before the red
    // "Failed" pill. The dot shows NO inline word — the cause lives in the
    // tooltip — and uses the neutral grey --muted-foreground token, never
    // the shared amber --warning.
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "failed",
          last_task_error: { code, message },
        }),
      ],
    });

    const { container } = renderPanel();

    const row = childRow(container, "conv_child");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(row).not.toHaveTextContent(/Disconnected/);
    expect(row).not.toHaveTextContent(/Failed/);
    expect(avatar).toHaveClass("bg-muted", "text-muted-foreground");
    expect(avatar).not.toHaveClass("text-warning", "text-destructive");
    expect(avatar.querySelector(".lucide-unplug")).not.toBeNull();
    expect(avatar).toHaveAttribute("aria-label", `Disconnected: ${message}`);
  });

  it("keeps rendering red 'Failed' for a genuine task failure (non-disconnect code)", () => {
    // Guard the hard constraint: only runner-disconnect/exit codes become
    // "Disconnected"; any other error code is a real failure and stays red.
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "failed",
          last_task_error: { code: "tool_error", message: "Tool raised ValueError" },
        }),
      ],
    });

    const { container } = renderPanel();

    const row = childRow(container, "conv_child");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(row).not.toHaveTextContent(/Failed/);
    expect(row).not.toHaveTextContent(/Disconnected/);
    expect(avatar).toHaveClass("bg-destructive/10", "text-destructive");
    expect(avatar.querySelector(".lucide-circle-alert")).not.toBeNull();
  });

  it.each([
    ["runner_disconnected", "Runner disconnected unexpectedly."],
    ["runner_failed_to_start", "runner exited before the first turn"],
  ])(
    "does not add a status avatar to the main harness for runner-disconnect code %s",
    (code, message) => {
      // The session snapshot collapses a runner exit to status "failed" but
      // preserves the cause in lastTaskError.code (runner_failed_to_start /
      // runner_disconnected). The main row must branch on it to render the
      // quiet grey disconnected dot rather than the red "Failed" pill.
      // Parametrized over BOTH disconnect codes, mirroring the child-row
      // it.each above so neither code can regress on the main row.
      useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
      useSessionMock.mockReturnValue({
        session: {
          id: "conv_root",
          agentId: "ag_root",
          agentName: null,
          runnerId: null,
          status: "failed",
          lastTaskError: { code, message },
          createdAt: 0,
          title: null,
          labels: {},
          items: [],
          pendingElicitations: [],
          permissionLevel: 4,
          parentSessionId: null,
          subAgentName: null,
        },
        isLoading: false,
        error: null,
      } as unknown as ReturnType<typeof useSession>);

      renderPanel({ rootSessionId: "conv_root" });

      const mainRow = screen.getByTestId("subagent-main-row");
      expect(mainRow).not.toHaveTextContent(/Disconnected/);
      expect(mainRow).not.toHaveTextContent(/Failed/);
      expect(within(mainRow).queryByTestId("subagent-status-avatar")).toBeNull();
    },
  );

  it("does not add a failure avatar to the main harness", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: null,
        runnerId: null,
        status: "failed",
        lastTaskError: { code: "turn_error", message: "turn setup failed" },
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
        kind: "default",
      },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useSession>);

    renderPanel({ rootSessionId: "conv_root" });

    const mainRow = screen.getByTestId("subagent-main-row");
    expect(mainRow).not.toHaveTextContent(/Failed/);
    expect(mainRow).not.toHaveTextContent(/Disconnected/);
    expect(within(mainRow).queryByTestId("subagent-status-avatar")).toBeNull();
  });

  it("does not add a working avatar to the main harness", () => {
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_root",
        agentId: "ag_root",
        agentName: null,
        runnerId: null,
        status: "running",
        kind: "default",
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
      },
      isLoading: false,
      error: null,
    });

    renderPanel({ rootSessionId: "conv_root" });

    const mainRow = screen.getByTestId("subagent-main-row");
    expect(mainRow.querySelector('[data-testid="running-dot"]')).toBeNull();
    expect(mainRow).not.toHaveTextContent(/Working/i);
    expect(within(mainRow).queryByTestId("subagent-status-avatar")).toBeNull();
  });

  it("renders the last_message_preview underneath the title when present", () => {
    mockChildTree({
      conv_parent: [
        {
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: "Searching the codebase for references to the old API…",
          pending_elicitations_count: 0,
        },
      ],
    });

    renderPanel();

    expect(
      screen.getByText("Searching the codebase for references to the old API…"),
    ).toBeInTheDocument();
  });

  it("renders tokenized state avatars with distinct icons", () => {
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "c_work",
          tool: "researcher",
          busy: true,
          current_task_status: "in_progress",
        }),
        childInfo({ id: "c_launch", tool: "researcher", current_task_status: "launching" }),
        childInfo({ id: "c_done", tool: "researcher", current_task_status: "completed" }),
        childInfo({ id: "c_idle", tool: "researcher" }),
        // A verbatim "other status" fallthrough — the GREY exception.
        childInfo({ id: "c_other", tool: "researcher", current_task_status: "cancelled" }),
        childInfo({ id: "c_fail", tool: "researcher", current_task_status: "failed" }),
      ],
    });

    const { container } = renderPanel();

    const avatarOf = (id: string) =>
      within(childRow(container, id)).getByTestId("subagent-status-avatar");

    expect(avatarOf("c_work")).toHaveClass("bg-muted", "text-muted-foreground");
    expect(avatarOf("c_work").querySelector('[data-testid="running-dot"]')).not.toBeNull();
    expect(avatarOf("c_launch").querySelector('[data-testid="running-dot"]')).not.toBeNull();
    expect(avatarOf("c_done")).toHaveClass("bg-success/10", "text-success");
    expect(avatarOf("c_done").querySelector(".lucide-check")).not.toBeNull();
    expect(avatarOf("c_idle")).toHaveClass("bg-muted", "text-muted-foreground");
    expect(avatarOf("c_idle").querySelector(".lucide-pause")).not.toBeNull();
    expect(avatarOf("c_other").querySelector(".lucide-ellipsis")).not.toBeNull();
    expect(avatarOf("c_fail")).toHaveClass("bg-destructive/10", "text-destructive");
    expect(avatarOf("c_fail").querySelector(".lucide-circle-alert")).not.toBeNull();

    expect(container.querySelector(".bg-amber-500")).toBeNull();
    expect(container.querySelector(".bg-emerald-500")).toBeNull();
    expect(container.querySelector(".bg-red-500")).toBeNull();
  });

  it("surfaces an awaiting-input status avatar for a child parked on an elicitation", () => {
    mockChildTree({
      conv_parent: [
        // Parked on a prompt while its turn is still live (busy=true).
        // Awaiting must outrank busy so the user sees it needs input.
        childInfo({
          id: "c_await",
          tool: "researcher",
          busy: true,
          pending_elicitations_count: 1,
        }),
      ],
    });

    const { container } = renderPanel();

    const row = childRow(container, "c_await");
    const avatar = within(row).getByTestId("subagent-status-avatar");
    expect(row).not.toHaveTextContent(/Needs response/);
    expect(avatar).toHaveAttribute("aria-label", "Needs response");
    expect(avatar).toHaveClass("bg-warning/15", "text-warning");
    expect(avatar.querySelector(".lucide-circle-question-mark")).not.toBeNull();
    expect(row.querySelector('[data-testid="running-dot"]')).toBeNull();
  });

  it("keeps state names out of row copy while preserving accessible labels", () => {
    mockChildTree({
      conv_parent: [
        childInfo({ id: "c_launch", tool: "researcher", current_task_status: "launching" }),
        childInfo({ id: "c_work", tool: "researcher", busy: true }),
        childInfo({ id: "c_done", tool: "researcher", current_task_status: "completed" }),
        childInfo({ id: "c_idle", tool: "researcher" }),
        childInfo({ id: "c_cancel", tool: "researcher", current_task_status: "cancelled" }),
      ],
    });

    const { container } = renderPanel();

    expect(childRow(container, "c_launch")).not.toHaveTextContent(/Launching/);
    expect(childRow(container, "c_work")).not.toHaveTextContent(/Working/);
    expect(childRow(container, "c_done")).not.toHaveTextContent(/Done/);
    expect(childRow(container, "c_idle")).not.toHaveTextContent(/Idle/);
    expect(childRow(container, "c_cancel")).not.toHaveTextContent(/cancelled/);
    expect(
      within(childRow(container, "c_launch")).getByTestId("subagent-status-avatar"),
    ).toHaveAttribute("aria-label", "Launching");
    expect(
      within(childRow(container, "c_work")).getByTestId("subagent-status-avatar"),
    ).toHaveAttribute("aria-label", "Working");
    expect(
      within(childRow(container, "c_idle")).getByTestId("subagent-status-avatar"),
    ).toHaveAttribute("aria-label", "Idle");
    expect(
      within(childRow(container, "c_cancel")).getByTestId("subagent-status-avatar"),
    ).toHaveAttribute("aria-label", "cancelled");
  });

  it("renders the status avatar before the title-line agent avatar", () => {
    mockChildTree({
      conv_parent: [childInfo({ id: "c_agent", tool: "researcher" })],
    });

    const { container } = renderPanel();

    const row = childRow(container, "c_agent");
    const statusAvatar = within(row).getByTestId("subagent-status-avatar");
    const agentAvatar = within(row).getByTestId("subagent-agent-avatar");
    expect(statusAvatar.nextElementSibling).toContainElement(agentAvatar);
    expect(agentAvatar.parentElement).toHaveTextContent("researcher");
  });

  it("de-emphasizes settled (done/idle) rows, but never the working or active row", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "c_work", tool: "researcher", busy: true }),
        childInfo({ id: "c_done", tool: "researcher", current_task_status: "completed" }),
        childInfo({ id: "c_idle", tool: "researcher" }),
      ],
    });

    // Viewing c_done makes it the active row; active must win over dimming.
    const { container } = renderPanel({ conversationId: "c_done", rootSessionId: "conv_root" });

    // Working stays full-strength so it dominates the list.
    expect(childRow(container, "c_work").className.split(/\s+/)).not.toContain("opacity-60");
    // Settled-and-not-active row is dimmed.
    expect(childRow(container, "c_idle").className.split(/\s+/)).toContain("opacity-60");
    // Settled row you're viewing is not dimmed (active beats dim).
    expect(childRow(container, "c_done").className.split(/\s+/)).not.toContain("opacity-60");
  });

  it("renders a distinct, role-specific icon per agent type", () => {
    mockChildTree({
      conv_parent: [
        childInfo({ id: "c_explore", tool: "Explore", busy: true }),
        childInfo({ id: "c_code", tool: "frontend_engineer", busy: true }),
      ],
    });

    const { container } = renderPanel();

    // The "all Explore look alike" fix: distinct roles get distinct glyphs,
    // and the icon is actually wired into the row. (Exact type→icon mapping
    // is verified by the it.each unit test below.) Comparing class inequality
    // avoids hardcoding lucide's internal names; if the map regressed to one
    // icon for all types, the two classes would be equal and this would fail.
    // Skip the decorative nesting connector (shared by every row) and assert
    // on the role icon, which is what varies per agent type.
    const exploreIcon = childRow(container, "c_explore").querySelector(
      '[data-testid="subagent-agent-avatar"] svg',
    );
    const codeIcon = childRow(container, "c_code").querySelector(
      '[data-testid="subagent-agent-avatar"] svg',
    );
    expect(exploreIcon).not.toBeNull();
    expect(codeIcon).not.toBeNull();
    expect(exploreIcon?.getAttribute("class")).not.toEqual(codeIcon?.getAttribute("class"));
  });

  it("strips session-scoped search params from rail navigation hrefs", () => {
    // Regression guard for the bug where clicking a sub-agent row
    // preserved the previous session's ``?file=…`` query param. The
    // conversation-switch effect in AppShell would then re-open the
    // file viewer for that path against the new session — yanking
    // the user into the file rail unexpectedly.
    //
    // The fix strips ``file``/``diff``/``comment``/``view`` on rail
    // Links (both ``main`` and child rows). We assert via the
    // rendered href: react-router-dom resolves ``<Link to={{
    // pathname, search }}>`` to ``<a href="pathname?search">``, so a
    // stale session param must not appear in the href.
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_child_a",
          tool: "researcher",
          session_name: "auth",
        }),
      ],
    });

    renderPanel({
      rootSessionId: "conv_root",
      // Simulate stale session-scoped params carried over from the
      // previous session — the bug condition the fix targets. All five
      // are listed so any regression that drops a key from the shared
      // session-scoped search-param list surfaces here.
      initialEntries: [
        "/c/conv_root?file=existing.txt&diff=1&comment=c1&view=changed&message=msg_1",
      ],
    });

    const main = screen.getByTestId("subagent-main-row");
    expect(main).toHaveAttribute("href", "/c/conv_root");
    expect(main.getAttribute("href")).not.toContain("?");

    const child = screen.getByTestId("subagent-row");
    expect(child).toHaveAttribute("href", "/c/conv_child_a");
    expect(child.getAttribute("href")).not.toContain("?");
  });

  it("preserves global search params (?debug=1) across rail navigation", () => {
    // Regression guard: ``?debug=1`` powers ``useDebugMode()`` which
    // reveals execution-log entries in the rail. The earlier fix
    // cleared all search params on rail navigation, which silently
    // turned debug mode off when switching agents. Only the
    // session-scoped params should be stripped — anything else
    // (debug, future global flags) must survive.
    mockChildTree({
      conv_root: [childInfo({ id: "conv_child_a", tool: "researcher" })],
    });

    renderPanel({
      rootSessionId: "conv_root",
      initialEntries: ["/c/conv_root?file=foo.txt&debug=1"],
    });

    // Both rows must keep ``?debug=1`` while dropping ``file=``.
    const main = screen.getByTestId("subagent-main-row");
    expect(main.getAttribute("href")).toBe("/c/conv_root?debug=1");

    const child = screen.getByTestId("subagent-row");
    expect(child.getAttribute("href")).toBe("/c/conv_child_a?debug=1");
  });

  it.each(ICON_CASES)("maps agent type %s to its category icon", (tool, expected) => {
    // Substring precedence matters: "code-reviewer" must hit review before
    // code, "pr-test-analyzer" must hit test — a wrong branch order regresses.
    expect(iconForAgentType(tool)).toBe(expected);
  });

  it("shows instance names for user-added and normal spawned sub-agents", () => {
    // A user-added agent ("ui:<agent>:<name>" title) should display the name
    // the user typed (e.g. "jimmy"), NOT the agent type — the user named this
    // instance and the icon already conveys the type. Normal LLM-spawned
    // sub-agents use the same display rule: show the explicit task label, not
    // the raw sub-agent type. Regression guard for the reported bugs where
    // rows showed "claude-native-ui", "codex", or "researcher" instead of the
    // meaningful instance label.
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_added",
          title: "ui:claude-native-ui:jimmy",
          task_summary: null,
          tool: "claude-native-ui",
          session_name: "jimmy",
        }),
        childInfo({
          id: "conv_llm",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
        }),
      ],
    });

    const { container } = renderPanel();

    const added = childRow(container, "conv_added");
    expect(added).toHaveTextContent("jimmy");
    expect(added).not.toHaveTextContent("claude-native-ui");
    const llmSpawned = childRow(container, "conv_llm");
    expect(llmSpawned).toHaveTextContent("auth");
    expect(llmSpawned).not.toHaveTextContent("researcher");
  });

  it("shows the Task description for Claude Code sub-agents, never the hex id", () => {
    // A Claude sub-agent's title is "<agentType>:<subagentId>", a per-parent
    // uniqueness key ending in an opaque hex id. Splitting it left the rail
    // showing bare ids — in a 21-worker wave, 17 indistinguishable rows. The
    // readable label rides on ``tool``: the Task description, else the agent
    // type's trailing segment (plugin-namespaced types carry their own colon).
    mockChildTree({
      conv_parent: [
        childInfo({
          id: "conv_described",
          title: "general-purpose:a09d1dd1d8dbc0151",
          tool: "wave-worker-696",
          session_name: "a09d1dd1d8dbc0151",
          labels: {
            "omnigent.wrapper": "claude-code-native-ui-subagent",
            "omnigent.claude_native.description": "wave-worker-696",
          },
        }),
        childInfo({
          id: "conv_namespaced",
          title: "rpw-published:debug-lead:a361e6a6aa05689cb",
          tool: "debug-lead",
          session_name: "a361e6a6aa05689cb",
          labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        }),
      ],
    });

    const { container } = renderPanel();

    const described = childRow(container, "conv_described");
    expect(described).toHaveTextContent("wave-worker-696");
    expect(described).not.toHaveTextContent("a09d1dd1d8dbc0151");
    const namespaced = childRow(container, "conv_namespaced");
    expect(namespaced).toHaveTextContent("debug-lead");
    expect(namespaced).not.toHaveTextContent("a361e6a6aa05689cb");
  });

  it("renders grandchildren and deeper levels indented under their parents", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "conv_child", tool: "researcher", session_name: "auth" })],
      conv_child: [childInfo({ id: "conv_grandchild", tool: "Explore", session_name: "files" })],
      conv_grandchild: [childInfo({ id: "conv_ggchild", tool: "Explore", session_name: "deep" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    // Depth-first order: each child is followed by its own subtree.
    const rows = screen.getAllByTestId("subagent-row");
    expect(rows.map((r) => r.getAttribute("data-child-session-id"))).toEqual([
      "conv_child",
      "conv_grandchild",
      "conv_ggchild",
    ]);
    expect(childRow(container, "conv_child")).toHaveAttribute("data-depth", "1");
    expect(childRow(container, "conv_grandchild")).toHaveAttribute("data-depth", "2");
    expect(childRow(container, "conv_ggchild")).toHaveAttribute("data-depth", "3");
    // Each level steps its left gutter in by one unit so the rows read
    // as a tree, with each child connector aligned to its parent label.
    const pad = (id: string) => parseInt(childRow(container, id).style.paddingLeft, 10);
    expect(pad("conv_grandchild") - pad("conv_child")).toBe(64);
    expect(pad("conv_ggchild") - pad("conv_grandchild")).toBe(90);
  });

  it("uses the circle-dot connector only for first-level leaf nodes", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_leaf", tool: "Explore", session_name: "leaf" }),
        childInfo({ id: "conv_parent", tool: "Explore", session_name: "parent" }),
      ],
      conv_parent: [childInfo({ id: "conv_nested", tool: "Explore", session_name: "nested" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const firstLevelConnector = childRow(container, "conv_leaf").querySelector(
      "[data-subagent-connector]",
    );
    expect(firstLevelConnector).toHaveClass("lucide-circle-dot");
    expect(
      childRow(container, "conv_nested").querySelector("[data-subagent-connector]"),
    ).toHaveClass("lucide-corner-down-right");
  });

  it("stops the root dotted guide at the last first-level node", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_first", tool: "Explore", session_name: "first" }),
        childInfo({ id: "conv_last", tool: "Explore", session_name: "last" }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    expect(
      childRow(container, "conv_first")
        .closest("li")
        ?.querySelector('[data-root-guide-segment="lower"]'),
    ).not.toBeNull();
    expect(
      childRow(container, "conv_last")
        .closest("li")
        ?.querySelector('[data-root-guide-segment="lower"]'),
    ).toBeNull();
  });

  it("collapses and expands a row's nested subagents", () => {
    mockChildTree({
      conv_root: [
        childInfo({ id: "conv_child", tool: "researcher", session_name: "auth" }),
        childInfo({ id: "conv_leaf", tool: "Explore", session_name: "leaf" }),
      ],
      conv_child: [childInfo({ id: "conv_grandchild", tool: "Explore", session_name: "files" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    expect(childRow(container, "conv_grandchild")).toBeInTheDocument();
    expect(screen.getAllByTestId("subagent-collapse-toggle")).toHaveLength(1);

    const toggle = screen.getByTestId("subagent-collapse-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveAttribute("aria-label", "Collapse subagents");
    expect(toggle).toHaveClass("size-6");

    fireEvent.click(toggle);

    expect(container.querySelector('[data-child-session-id="conv_grandchild"]')).toBeNull();
    expect(childRow(container, "conv_leaf")).toBeInTheDocument();
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(toggle).toHaveAttribute("aria-label", "Expand subagents");

    fireEvent.click(toggle);

    expect(childRow(container, "conv_grandchild")).toBeInTheDocument();
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(toggle).toHaveAttribute("aria-label", "Collapse subagents");
  });

  it("preserves a nested row's collapsed state when its parent unmounts it", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "conv_child", tool: "researcher", session_name: "auth" })],
      conv_child: [childInfo({ id: "conv_grandchild", tool: "Explore", session_name: "files" })],
      conv_grandchild: [childInfo({ id: "conv_ggchild", tool: "Explore", session_name: "deep" })],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const childToggle = collapseToggleFor(container, "conv_child");
    const grandchildToggle = collapseToggleFor(container, "conv_grandchild");

    fireEvent.click(grandchildToggle);
    expect(container.querySelector('[data-child-session-id="conv_ggchild"]')).toBeNull();
    expect(grandchildToggle).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(childToggle);
    expect(container.querySelector('[data-child-session-id="conv_grandchild"]')).toBeNull();

    fireEvent.click(childToggle);
    expect(childRow(container, "conv_grandchild")).toBeInTheDocument();
    expect(container.querySelector('[data-child-session-id="conv_ggchild"]')).toBeNull();
    expect(collapseToggleFor(container, "conv_grandchild")).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });

  it("stops fetching and rendering below the depth cap", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "c1", tool: "researcher" })],
      c1: [childInfo({ id: "c2", tool: "researcher" })],
      c2: [childInfo({ id: "c3", tool: "researcher" })],
      // Beyond the cap: must never be fetched or rendered.
      c3: [childInfo({ id: "c4", tool: "researcher" })],
    });

    renderPanel({ rootSessionId: "conv_root" });

    expect(
      screen.getAllByTestId("subagent-row").map((r) => r.getAttribute("data-child-session-id")),
    ).toEqual(["c1", "c2", "c3"]);
    // The depth-3 row's child query is disabled (null id) instead of
    // fetching c3's children.
    expect(useChildSessionsMock).toHaveBeenCalledWith(null, undefined, expect.anything());
    expect(useChildSessionsMock).not.toHaveBeenCalledWith("c3", undefined, expect.anything());
  });

  it("shows the router's model on a routed sub-agent row, and nothing when unrouted", () => {
    // Per-subagent routing visibility: the row carries the short model name
    // the router picked. An unrouted sibling must stay unchanged — the pill
    // would otherwise imply a decision that never happened.
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_routed",
          tool: "researcher",
          routed_model: "databricks-claude-sonnet-5",
        }),
        childInfo({ id: "conv_plain", tool: "researcher" }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const routed = childRow(container, "conv_routed");
    expect(within(routed).getByTestId("subagent-routed-model").textContent).toBe("sonnet");
    expect(
      within(childRow(container, "conv_plain")).queryByTestId("subagent-routed-model"),
    ).toBeNull();
  });

  it("shows each sub-agent's type and model, marking a model its parent also runs", () => {
    useSessionMock.mockReturnValue({
      session: { ...ROOT_SESSION, llmModel: "databricks-claude-opus-4-8" },
      isLoading: false,
      error: null,
    });
    mockChildTree({
      conv_root: [
        childInfo({
          id: "conv_haiku",
          tool: "Find the auth flow",
          agent_type: "Explore",
          model: "claude-haiku-4-5",
        }),
        childInfo({
          id: "conv_inherits",
          tool: "Review the diff",
          agent_type: "general-purpose",
          model: "claude-opus-4-8",
        }),
        // A harness that reports neither shows no badges.
        childInfo({ id: "conv_unknown", tool: "mathutils" }),
        // A routed child keeps its routing chip instead of a second model badge.
        childInfo({
          id: "conv_routed",
          tool: "researcher",
          agent_type: "researcher",
          model: "databricks-claude-sonnet-5",
          routed_model: "databricks-claude-sonnet-5",
        }),
        // A child reporting a different model than the router picked shows both.
        childInfo({
          id: "conv_rerouted",
          tool: "Summarize",
          model: "claude-haiku-4-5",
          routed_model: "databricks-claude-sonnet-5",
        }),
        // Routed, but its harness reported no model yet.
        childInfo({
          id: "conv_routed_only",
          tool: "Plan",
          routed_model: "databricks-claude-sonnet-5",
        }),
      ],
      conv_routed_only: [
        childInfo({ id: "conv_routed_grandchild", tool: "Draft", model: "claude-sonnet-5" }),
      ],
      conv_haiku: [
        childInfo({
          id: "conv_grandchild",
          tool: "Scan tests",
          agent_type: "Explore",
          model: "claude-haiku-4-5",
        }),
      ],
    });

    const { container } = renderPanel({ rootSessionId: "conv_root" });

    const haiku = within(childRow(container, "conv_haiku"));
    expect(haiku.getByTestId("subagent-type-badge").textContent).toBe("Explore");
    const haikuModel = haiku.getByTestId("subagent-model-badge");
    expect(haikuModel.textContent).toBe("haiku");
    expect(haikuModel).toHaveAttribute("title", "Model: claude-haiku-4-5");
    expect(haikuModel).not.toHaveAttribute("data-inherited");

    const inherits = within(childRow(container, "conv_inherits")).getByTestId(
      "subagent-model-badge",
    );
    expect(inherits).toHaveAttribute("data-inherited", "true");
    expect(inherits.textContent).toBe("opusinherited");

    // A grandchild compares against its own parent row, not the root, and a
    // routed parent's model is the one the router picked.
    for (const grandchildId of ["conv_grandchild", "conv_routed_grandchild"]) {
      expect(
        within(childRow(container, grandchildId)).getByTestId("subagent-model-badge"),
      ).toHaveAttribute("data-inherited", "true");
    }

    expect(
      within(childRow(container, "conv_unknown")).queryByTestId("subagent-identity-badges"),
    ).toBeNull();

    // The type repeats the row label and the model is in the routing chip.
    const routed = within(childRow(container, "conv_routed"));
    expect(routed.getByTestId("subagent-routed-model").textContent).toBe("sonnet");
    expect(routed.queryByTestId("subagent-identity-badges")).toBeNull();
    const rerouted = within(childRow(container, "conv_rerouted"));
    expect(rerouted.getByTestId("subagent-routed-model").textContent).toBe("sonnet");
    expect(rerouted.getByTestId("subagent-model-badge").textContent).toBe("haiku");
  });

  it("highlights the active grandchild row", () => {
    mockChildTree({
      conv_root: [childInfo({ id: "conv_child", tool: "researcher" })],
      conv_child: [childInfo({ id: "conv_grandchild", tool: "Explore" })],
    });

    const { container } = renderPanel({
      conversationId: "conv_grandchild",
      rootSessionId: "conv_root",
    });

    expect(childRow(container, "conv_grandchild").className.split(/\s+/)).toContain("bg-accent");
    expect(childRow(container, "conv_child").className.split(/\s+/)).not.toContain("bg-accent");
  });
});
