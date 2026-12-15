import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ComponentType, MouseEvent, ReactNode } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AgentCosts } from "@/hooks/useAgentCosts";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import { childSessionsQueryKey, type ChildSessionInfo } from "@/hooks/useChildSessions";
import { setOmnigentHostConfig } from "@/lib/host";
import { writeOpenSubagentsInPanel } from "@/lib/subagentPanelPreferences";
import { SubagentPanelOpenerContext } from "./subagentPanelOpener";
import { SubagentsGraphView } from "./SubagentsGraphView";

// The real canvas exhausts jsdom's memory; this stand-in renders one button per
// node, forwards clicks the way React Flow's `onNodeClick` does, and renders each
// node's component beside it.
interface StubNode {
  id: string;
  type: string;
  data: { sessionId: string };
}
vi.mock("@xyflow/react", () => ({
  ReactFlow: ({
    nodes,
    nodeTypes,
    onNodeClick,
  }: {
    nodes: StubNode[];
    nodeTypes: Record<string, ComponentType<{ data: StubNode["data"] }>>;
    onNodeClick: (event: MouseEvent, node: StubNode) => void;
    children?: ReactNode;
  }) => (
    <div>
      {nodes.map((node) => {
        const NodeComponent = nodeTypes[node.type];
        return (
          <div key={node.id} data-testid={`graph-node-${node.id}`}>
            <button type="button" onClick={(event) => onNodeClick(event, node)}>
              {node.data.sessionId}
            </button>
            <NodeComponent data={node.data} />
          </div>
        );
      })}
    </div>
  ),
  Background: () => null,
  Handle: () => null,
  Position: { Top: "top", Bottom: "bottom" },
  useReactFlow: () => ({ zoomIn: vi.fn(), zoomOut: vi.fn(), fitView: vi.fn() }),
}));
vi.mock("@xyflow/react/dist/style.css", () => ({}));

const child: ChildSessionInfo = {
  id: "conv_child",
  title: "researcher:auth",
  task_summary: null,
  tool: "researcher",
  session_name: "auth",
  current_task_status: null,
  busy: false,
  last_message_preview: null,
  pending_elicitations_count: 0,
};
// Stable arrays: the view compares child lists by identity across renders.
const rootChildren = [child];
const noChildren: ChildSessionInfo[] = [];
// The poll test reads child lists through the real hook instead.
const childSessions = vi.hoisted(() => ({ real: false }));
vi.mock("@/hooks/useChildSessions", async (importOriginal) => {
  const actual = await importOriginal<typeof UseChildSessionsModule>();
  return {
    ...actual,
    useChildSessions: (id: string | null, ...poll: [] | [number]) =>
      childSessions.real
        ? actual.useChildSessions(id, ...poll)
        : {
            children: id === "conv_root" ? rootChildren : noChildren,
            isLoading: false,
            error: null,
          },
  };
});
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: () => ({ session: null, isLoading: false, error: null }),
}));

function CurrentPath() {
  const location = useLocation();
  return <output data-testid="current-path">{location.pathname + location.search}</output>;
}

function renderGraph(opener: (id: string) => boolean, initialEntry = "/c/conv_root") {
  render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <SubagentPanelOpenerContext.Provider value={opener}>
        <SubagentsGraphView
          conversationId="conv_root"
          rootSessionId="conv_root"
          subAgentParents={{ ids: new Set(), incomplete: false }}
        />
      </SubagentPanelOpenerContext.Provider>
      <CurrentPath />
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  localStorage.clear();
  childSessions.real = false;
  setOmnigentHostConfig({});
});

describe("SubagentsGraphView node clicks", () => {
  it("opens a sub-agent node in the Workspace panel when the setting is on", () => {
    writeOpenSubagentsInPanel(true);
    const opener = vi.fn(() => true);
    renderGraph(opener);

    fireEvent.click(screen.getByRole("button", { name: "conv_child" }));

    expect(opener).toHaveBeenCalledWith("conv_child");
    expect(screen.getByTestId("current-path")).toHaveTextContent("/c/conv_root");
  });

  it("navigates to a sub-agent node when the setting is off", () => {
    const opener = vi.fn(() => true);
    renderGraph(opener);

    fireEvent.click(screen.getByRole("button", { name: "conv_child" }));

    expect(opener).not.toHaveBeenCalled();
    expect(screen.getByTestId("current-path")).toHaveTextContent("/c/conv_child");
  });

  it("navigates when the opener refuses the node, as AppShell's does for the root", () => {
    writeOpenSubagentsInPanel(true);
    const opener = vi.fn((id: string) => id !== "conv_root");
    // Navigating to the root drops the file viewer param, so the URL shows the click landed.
    renderGraph(opener, "/c/conv_root?file=notes.md");

    fireEvent.click(screen.getByRole("button", { name: "conv_root" }));

    expect(opener).toHaveBeenCalledWith("conv_root");
    expect(screen.getByTestId("current-path").textContent).toBe("/c/conv_root");
  });

  it("shows each node's cost, marking estimates, and drops one that becomes unknown", () => {
    const graph = (costs: AgentCosts) => (
      <MemoryRouter initialEntries={["/c/conv_root"]}>
        <SubagentsGraphView
          conversationId="conv_root"
          rootSessionId="conv_root"
          subAgentParents={{ ids: new Set(), incomplete: false }}
          costs={costs}
        />
      </MemoryRouter>
    );
    const costOf = (id: string) =>
      screen.getByTestId(`graph-node-${id}`).querySelector('[data-testid="subagent-cost"]')
        ?.textContent ?? null;
    const { rerender } = render(
      graph(
        new Map([
          ["conv_root", { costUsd: 1.5, estimated: false }],
          ["conv_child", { costUsd: 0.25, estimated: true }],
        ]),
      ),
    );
    expect([costOf("conv_root"), costOf("conv_child")]).toEqual(["$1.50", "~$0.25"]);

    // A later poll updates the same graph in place.
    rerender(graph(new Map([["conv_root", { costUsd: 2, estimated: false }]])));
    expect([costOf("conv_root"), costOf("conv_child")]).toEqual(["$2.00", null]);
  });

  /** The graph on the real child hook: `lists` is each session's children on the fake server. */
  function renderOnServer(lists: Record<string, string[]>, incomplete: boolean) {
    childSessions.real = true;
    const client = new QueryClient();
    client.setQueryData(childSessionsQueryKey("conv_root"), [{ ...child, id: "c1" }]);
    const requested: string[] = [];
    vi.stubGlobal("fetch", async (url: string) => {
      requested.push(url);
      const data = (lists[url.split("/")[3]] ?? []).map((id) => ({ id, busy: false }));
      return new Response(JSON.stringify({ object: "list", data }));
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SubagentsGraphView
            conversationId="conv_root"
            rootSessionId="conv_root"
            subAgentParents={{ ids: new Set(), incomplete }}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    return requested;
  }

  it("settles on a node whose child list was never requested", async () => {
    // A list without rows must keep one identity, or the collectors re-render without end.
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      const requested = renderOnServer({ c1: ["g1"] }, false);
      await screen.findByRole("button", { name: "c1" });
      await act(async () => {
        await new Promise((resolve) => {
          setTimeout(resolve, 50);
        });
      });

      expect(errors.mock.calls.flat().join(" ")).not.toContain("Maximum update depth");
      expect(requested).toEqual([]);
      expect(screen.queryByRole("button", { name: "g1" })).toBeNull();
    } finally {
      errors.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("asks every node for its sub-agents when the tree listing is incomplete", async () => {
    // A failed or capped listing can't say which nodes have sub-agents, and the
    // graph has no viewport to follow, so it must not draw them as missing.
    try {
      renderOnServer({ c1: ["g1"] }, true);

      expect(await screen.findByRole("button", { name: "g1" })).toBeTruthy();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("polls each descendant list at a host-supplied interval", async () => {
    // The graph replaces the list rows, so the lists of nodes with sub-agents
    // must poll, or a grandchild whose push was missed never appears.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    setOmnigentHostConfig({ pollIntervals: { childSessions: 30 } });
    childSessions.real = true;
    // Lists the panel has already loaded, so the view starts from cached rows.
    const client = new QueryClient();
    client.setQueryData(childSessionsQueryKey("conv_root"), [{ ...child, id: "c1" }]);
    client.setQueryData(childSessionsQueryKey("c1"), []);
    client.setQueryData(childSessionsQueryKey("g1"), []);
    // Each list's next poll answers with the server's current children.
    const lists: Record<string, string[]> = { conv_root: ["c1"], c1: ["g1"] };
    vi.stubGlobal("fetch", async (url: string) => {
      const data = (lists[url.split("/")[3]] ?? []).map((id) => ({ id, busy: false }));
      return new Response(JSON.stringify({ object: "list", data }));
    });
    try {
      render(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <SubagentsGraphView
              conversationId="conv_root"
              rootSessionId="conv_root"
              subAgentParents={{ ids: new Set(["c1"]), incomplete: false }}
            />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      await screen.findByRole("button", { name: "c1" });

      await act(async () => vi.advanceTimersByTimeAsync(30_000));
      await waitFor(() => expect(screen.getByRole("button", { name: "g1" })).toBeTruthy());
    } finally {
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });
});
