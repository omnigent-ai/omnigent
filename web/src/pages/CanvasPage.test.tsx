// Tests for the Canvas page (`/canvas`). React Flow is stubbed to a plain list
// that exposes the props the page drives (nodes, drag-stop, click), and
// the session loader and project hook are mocked at their seams; the layout,
// storage, and card modules run for real.

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type * as xyflow from "@xyflow/react";
import type { CreatedProject } from "@/shell/NewProjectButton";
import { MemoryRouter, Route, Routes, useLocation, useMatch, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation, ProjectSummary } from "@/hooks/useConversations";
import * as conversationsHook from "@/hooks/useConversations";
import * as canvasSessions from "@/canvas/canvasSessions";
import { PROJECT_LABEL_KEY } from "@/lib/sessionListCache";
import {
  activeCanvasStorageKey,
  canvasLayoutStorageKey,
  readCanvasLayout,
} from "@/canvas/canvasStorage";
import { CanvasPage } from "./CanvasPage";

const { flowProps, flowFitView, flowSetViewport, flowApi, viewerIdRef } = vi.hoisted(() => {
  // Like the real fitView, resolves once the fitted viewport is applied.
  const fitViewMock = vi.fn(async () => true);
  const setViewportMock = vi.fn<(viewport: xyflow.Viewport) => Promise<boolean>>(async () => true);
  return {
    flowProps: { current: null as Record<string, unknown> | null },
    flowFitView: fitViewMock,
    flowSetViewport: setViewportMock,
    flowApi: {
      fitView: fitViewMock,
      getViewport: vi.fn(() => ({ x: 0, y: 0, zoom: 1 })),
      setViewport: setViewportMock,
      zoomIn: vi.fn(),
      zoomOut: vi.fn(),
    },
    viewerIdRef: { current: null as string | null },
  };
});

vi.mock("@xyflow/react", async (importActual) => ({
  ReactFlowProvider: ({ children }: { children: ReactNode }) => children,
  ReactFlow: (props: Record<string, unknown>) => {
    flowProps.current = props;
    const nodes = props.nodes as {
      id: string;
      position: { x: number; y: number };
      selected?: boolean;
    }[];
    return (
      <div data-testid="react-flow">
        {nodes.map((node) => (
          <button
            key={node.id}
            type="button"
            data-testid={`flow-node-${node.id}`}
            data-x={node.position?.x}
            data-y={node.position?.y}
            data-selected={node.selected ? "true" : "false"}
            onClick={() =>
              (props.onNodeClick as (event: MouseEvent, value: unknown) => void)(
                new MouseEvent("click"),
                node,
              )
            }
          >
            {node.id}
          </button>
        ))}
        {props.children as ReactNode}
      </div>
    );
  },
  Background: () => null,
  useReactFlow: () => ({ ...flowApi }),
  // The real change reducer, so selection changes reported through
  // onNodesChange land on the node objects like they do in the app.
  applyNodeChanges: (await importActual<typeof xyflow>()).applyNodeChanges,
}));

vi.mock("@/hooks/useConversations", async (importActual) => ({
  ...(await importActual<typeof conversationsHook>()),
  useProjects: vi.fn(),
}));
vi.mock("@/canvas/canvasSessions", () => ({ useCanvasSessions: vi.fn() }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => viewerIdRef.current }));
vi.mock("@/shell/NewProjectButton", () => ({
  NewProjectButton: ({
    onCreated,
  }: {
    onCreated: (name: string, created: CreatedProject) => void;
  }) => (
    <>
      <button
        type="button"
        onClick={() => onCreated("Release", { id: "proj_release", factory: false })}
      >
        New project
      </button>
      <button
        type="button"
        onClick={() =>
          onCreated("Release", { id: "proj_release", factory: true, leadSessionId: "conv_lead" })
        }
      >
        New Factory project
      </button>
    </>
  ),
}));

function conversation(id: string, updatedAt: number, overrides: Partial<Conversation> = {}) {
  return {
    id,
    object: "conversation",
    title: `Title ${id}`,
    created_at: 1,
    updated_at: updatedAt,
    labels: {},
    permission_level: null,
    status: "idle",
    workspace: `/workspace/${id}`,
    ...overrides,
  } as Conversation;
}

function sessionsStub(
  rows: Conversation[],
  overrides: Partial<canvasSessions.CanvasSessions> = {},
): canvasSessions.CanvasSessions {
  return {
    sessions: rows,
    loaded: true,
    loadingMore: false,
    complete: true,
    networkConfirmed: true,
    error: null,
    refresh: vi.fn(async () => undefined),
    ...overrides,
  };
}

function projectsStub(
  projects: ProjectSummary[] | undefined,
  overrides: Partial<ReturnType<typeof conversationsHook.useProjects>> = {},
) {
  return { data: projects, ...overrides } as unknown as ReturnType<
    typeof conversationsHook.useProjects
  >;
}

// A deferred fitView: the surface stays hidden until the returned resolver runs.
// Throws if the component never calls fitView, so a missing fit fails loudly
// here instead of as a confusing downstream assertion.
function deferFit() {
  let applyFit = (_fitted: boolean): void => {
    throw new Error("fitView was never invoked");
  };
  flowFitView.mockImplementationOnce(
    () =>
      new Promise<boolean>((resolve) => {
        applyFit = resolve;
      }),
  );
  return (fitted: boolean) => applyFit(fitted);
}

function LocationProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <div data-testid="location">{`${location.pathname}${location.search}`}</div>
      <button type="button" onClick={() => navigate(-1)}>
        Back
      </button>
      <button type="button" onClick={() => navigate(1)}>
        Forward
      </button>
      <button
        type="button"
        onClick={() => navigate({ pathname: "/canvas", search: location.search })}
      >
        Close session
      </button>
    </>
  );
}

function RoutedCanvas() {
  const match = useMatch("/canvas/c/:conversationId");
  return <CanvasPage selectedSessionId={match?.params.conversationId ?? null} />;
}

function pageTree(initialEntry = "/canvas") {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <MemoryRouter initialEntries={[initialEntry]}>
          <Routes>
            <Route
              path="/canvas/*"
              element={
                <>
                  <RoutedCanvas />
                  <LocationProbe />
                </>
              }
            />
            <Route path="*" element={<LocationProbe />} />
          </Routes>
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>
  );
}

function renderPage(initialEntry = "/canvas") {
  return render(pageTree(initialEntry));
}

const PROJECTS: ProjectSummary[] = [
  { id: "proj_a", name: "Alpha", icon: "🔥" },
  { id: null, name: "Legacy" },
];

beforeEach(() => {
  window.localStorage.clear();
  viewerIdRef.current = null;
  flowProps.current = null;
  flowFitView.mockReset();
  flowSetViewport.mockReset().mockResolvedValue(true);
  flowApi.getViewport.mockReturnValue({ x: 0, y: 0, zoom: 1 });
  flowFitView.mockImplementation(async () => true);
  vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub([]));
  vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub([]));
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("CanvasPage", () => {
  it("renders loaded sessions as cards while later pages are still arriving", async () => {
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 3), conversation("conv_2", 2)], {
        loadingMore: true,
        complete: false,
        networkConfirmed: false,
      }),
    );
    renderPage();

    expect(screen.getByRole("heading", { name: "Canvas" })).toBeInTheDocument();
    expect(screen.getByTestId("flow-node-conv_1")).toBeInTheDocument();
    expect(screen.getByTestId("flow-node-conv_2")).toBeInTheDocument();
    expect(screen.getByText("2 sessions")).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "Loading sessions" })).toBeInTheDocument();
    // Whatever has arrived is kept in view; later pages refit as they land.
    await waitFor(() => expect(flowFitView).toHaveBeenCalled());
    expect(flowSetViewport).not.toHaveBeenCalled();
  });

  it("fits a completed canvas of any size and keeps the count quiet", async () => {
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub(Array.from({ length: 600 }, (_, index) => conversation(`conv_${index}`, index))),
    );
    renderPage();
    expect(screen.getByText("600 sessions")).toBeInTheDocument();
    expect(screen.queryByRole("status", { name: "Loading sessions" })).toBeNull();
    await waitFor(() => expect(flowFitView).toHaveBeenCalled());
    expect(flowSetViewport).not.toHaveBeenCalled();
    // Every card carries its size so the fit covers cards not yet rendered.
    const nodes = flowProps.current?.nodes as { initialWidth: number; initialHeight: number }[];
    expect(nodes).toHaveLength(600);
    expect(nodes[0]).toMatchObject({ initialWidth: 280, initialHeight: 132 });
    // Cards snap to the layout lattice while dragging.
    expect(flowProps.current).toMatchObject({ snapToGrid: true, snapGrid: [32, 32] });
  });

  it("refits on a tab change or layout reset, but not on status-only updates", async () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    const rows = [
      conversation("conv_main", 2),
      conversation("conv_alpha", 1, { project_id: "proj_a" }),
    ];
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    const { rerender } = renderPage();
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(1));

    // Same cards, new status: the view stays put.
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([{ ...rows[0], status: "running" }, rows[1]]),
    );
    rerender(pageTree());
    expect(screen.getByTestId("flow-node-conv_main")).toBeInTheDocument();
    expect(flowFitView).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByRole("button", { name: "Reset layout" }));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(3));
  });

  it("keeps the flow surface hidden until the restored view is fitted", async () => {
    const applyFit = deferFit();
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 2), conversation("conv_2", 1)]),
    );
    renderPage();

    // Cards are already built, but nothing may paint under the default
    // viewport: the surface stays hidden until the fitted view is in place.
    expect(flowFitView).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("flow-node-conv_1")).toBeInTheDocument();
    expect(screen.getByTestId("canvas-flow")).toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).toHaveAttribute("inert");

    await act(async () => applyFit(true));
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).not.toHaveAttribute("inert");
  });

  it("keeps the surface inert until fitted when it mounts after the loading screen", async () => {
    const applyFit = deferFit();
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([], { loaded: false, complete: false, networkConfirmed: false }),
    );
    const { rerender } = renderPage();

    // Cold load: the surface is not mounted yet, so the hide effect has no
    // container to mark. It must still apply once the first page arrives.
    expect(screen.queryByTestId("canvas-flow")).toBeNull();

    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 2)]),
    );
    rerender(pageTree());
    expect(flowFitView).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("canvas-flow")).toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).toHaveAttribute("inert");

    await act(async () => applyFit(true));
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).not.toHaveAttribute("inert");
  });

  it("re-hides a populated retry after an empty load failure until it is fitted", async () => {
    const applyFit = deferFit();
    // An empty load that failed reveals the surface so the user is not stuck
    // behind a blank page.
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([], { complete: false, networkConfirmed: false, error: "offline" }),
    );
    const { rerender } = renderPage();
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");

    // Retry on the same instance returns cards: the surface must hide again
    // until their first fit lands, never painting them under the default view.
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 2)]),
    );
    rerender(pageTree());
    expect(flowFitView).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("canvas-flow")).toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).toHaveAttribute("inert");

    await act(async () => applyFit(true));
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).not.toHaveAttribute("inert");
  });

  it("re-fits a previously fitted card set that returns after an empty settle", async () => {
    const rows = [conversation("conv_1", 2), conversation("conv_2", 1)];
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    const { rerender } = renderPage();
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");

    // The cards leave the canvas; the settled empty state reveals it.
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub([]));
    rerender(pageTree());
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");

    // The same cards return without a remount. Their fit must run again, so
    // the surface hides until it lands rather than painting them unfitted or
    // staying hidden forever behind the stale fitted key.
    const applyFit = deferFit();
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    rerender(pageTree());
    expect(flowFitView).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("canvas-flow")).toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).toHaveAttribute("inert");

    await act(async () => applyFit(true));
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).not.toHaveAttribute("inert");
  });

  it("ignores a superseded fit so a canvas switch cannot reveal an unfitted view", async () => {
    const resolvers: ((fitted: boolean) => void)[] = [];
    flowFitView.mockImplementation(
      () =>
        new Promise<boolean>((resolve) => {
          resolvers.push(resolve);
        }),
    );
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([
        conversation("conv_main", 2),
        conversation("conv_alpha", 1, { project_id: "proj_a" }),
      ]),
    );
    renderPage();

    // The first canvas is fitting; the surface is still hidden.
    await waitFor(() => expect(resolvers).toHaveLength(1));
    expect(screen.getByTestId("canvas-flow")).toHaveClass("opacity-0");

    // Switch canvas before that fit resolves: a second fit supersedes it.
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    await waitFor(() => expect(resolvers).toHaveLength(2));

    // The stale first fit resolving must not reveal the newer, unfitted canvas.
    await act(async () => resolvers[0](true));
    expect(screen.getByTestId("canvas-flow")).toHaveClass("opacity-0");

    // The current canvas's own fit reveals it.
    await act(async () => resolvers[1](true));
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");
  });

  it("keeps a not-yet-confirmed empty canvas hidden: late cards must not flash", async () => {
    // A cached preview can look empty while the canonical list is still on
    // the way; revealing now would paint the late cards under the default
    // viewport.
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([], { loadingMore: true, complete: false, networkConfirmed: false }),
    );
    const { rerender } = renderPage();
    expect(screen.getByTestId("canvas-flow")).toHaveClass("opacity-0");

    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 2)]),
    );
    rerender(pageTree());
    await waitFor(() => expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0"));
    expect(flowFitView).toHaveBeenCalled();
  });

  it("keeps an empty canvas hidden while the project list is still loading", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(undefined));
    renderPage();
    expect(screen.getByTestId("canvas-flow")).toHaveClass("opacity-0");
  });

  it("reveals an empty canvas once the session list fails to load", () => {
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([], { complete: false, networkConfirmed: false, error: "offline" }),
    );
    renderPage();
    expect(screen.getByRole("alert")).toHaveTextContent("Refresh failed: offline");
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");
    expect(screen.getByTestId("canvas-flow")).not.toHaveAttribute("inert");
  });

  it("reveals an empty canvas once the project list fails to load", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(
      projectsStub(undefined, { isError: true }),
    );
    renderPage();
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");
  });

  it("reveals the canvas when the fit fails: worst case is a flash, not a blank page", async () => {
    flowFitView.mockImplementationOnce(async () => {
      throw new Error("no fit");
    });
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 2)]),
    );
    renderPage();
    await waitFor(() => expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0"));
  });

  it("shows an empty canvas right away: there is no layout to restore", () => {
    renderPage();
    expect(screen.getByTestId("canvas-flow")).not.toHaveClass("opacity-0");
    expect(flowFitView).not.toHaveBeenCalled();
  });

  it("groups sessions into Main and project canvases and switches between them", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([
        conversation("conv_loose", 3),
        conversation("conv_alpha", 2, { project_id: "proj_a" }),
        conversation("conv_legacy", 1, { labels: { [PROJECT_LABEL_KEY]: "Legacy" } }),
      ]),
    );
    renderPage();

    const tabs = screen.getByRole("tablist");
    expect(
      within(tabs)
        .getAllByRole("tab")
        .map((tab) => tab.textContent),
    ).toEqual(["Main", "🔥Alpha", "Legacy"]);
    expect(screen.getByTestId("flow-node-conv_loose")).toBeInTheDocument();
    expect(screen.queryByTestId("flow-node-conv_alpha")).toBeNull();

    fireEvent.click(within(tabs).getByRole("tab", { name: "Alpha" }));
    expect(within(tabs).getByRole("tab", { name: "Alpha" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByTestId("flow-node-conv_alpha")).toBeInTheDocument();
    expect(screen.queryByTestId("flow-node-conv_loose")).toBeNull();
    expect(screen.getByText("1 session")).toBeInTheDocument();

    fireEvent.click(within(tabs).getByRole("tab", { name: "Legacy" }));
    expect(screen.getByTestId("flow-node-conv_legacy")).toBeInTheDocument();
  });

  it("restores the selected canvas from the URL and writes tab changes back to it", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_alpha", 2, { project_id: "proj_a" })]),
    );
    renderPage("/canvas?canvas=proj_a");

    expect(screen.getByRole("tab", { name: "Alpha" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("flow-node-conv_alpha")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: "Legacy" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/canvas?canvas=name%3ALegacy");

    fireEvent.click(screen.getByRole("tab", { name: "Main" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/canvas$/);
  });

  it("reopens the last selected canvas on a visit without a URL parameter", () => {
    viewerIdRef.current = "me";
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    const { unmount } = renderPage();
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    unmount();

    const revisit = renderPage();
    expect(screen.getByRole("tab", { name: "Alpha" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("location")).toHaveTextContent("/canvas?canvas=proj_a");
    revisit.unmount();

    // An explicit URL still wins over the remembered canvas.
    renderPage("/canvas?canvas=name%3ALegacy");
    expect(screen.getByRole("tab", { name: "Legacy" })).toHaveAttribute("aria-selected", "true");
    cleanup();
    renderPage();
    expect(screen.getByRole("tab", { name: "Legacy" })).toHaveAttribute("aria-selected", "true");
  });

  it("waits for viewer identity before restoring a remembered canvas", async () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    window.localStorage.setItem(activeCanvasStorageKey(null), "proj_a");
    window.localStorage.setItem(activeCanvasStorageKey("me"), "name:Legacy");
    const { rerender } = renderPage();

    expect(screen.getByRole("tab", { name: "Main" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/canvas$/);

    viewerIdRef.current = "me";
    rerender(pageTree());

    await waitFor(() =>
      expect(screen.getByRole("tab", { name: "Legacy" })).toHaveAttribute("aria-selected", "true"),
    );
    expect(screen.getByTestId("location")).toHaveTextContent("/canvas?canvas=name%3ALegacy");
    expect(window.localStorage.getItem(activeCanvasStorageKey("me"))).toBe("name:Legacy");
  });

  it("falls back to Main when the URL names a canvas that no longer exists", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    renderPage("/canvas?canvas=proj_gone");

    expect(screen.getByRole("tab", { name: "Main" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/canvas$/);
    // The stale choice is forgotten too, so the next visit does not retry it.
    cleanup();
    renderPage();
    expect(screen.getByRole("tab", { name: "Main" })).toHaveAttribute("aria-selected", "true");
  });

  it("shows explicit empty states per canvas", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_alpha", 2, { project_id: "proj_a" })]),
    );
    renderPage();
    expect(screen.getByText("No sessions outside projects")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Legacy" }));
    expect(screen.getByText("No sessions in Legacy")).toBeInTheDocument();
  });

  it("opens a session on one click and starts new sessions in the active project", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 1, { project_id: "proj_a" })]),
    );
    const { unmount } = renderPage();

    fireEvent.click(screen.getByTestId("canvas-new-session"));
    expect(screen.getByTestId("location")).toHaveTextContent("/?canvas=main");
    unmount();

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    fireEvent.click(screen.getByTestId("canvas-new-session"));
    expect(screen.getByTestId("location")).toHaveTextContent("/?canvas=proj_a&project=Alpha");
    cleanup();

    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    fireEvent.click(screen.getByTestId("flow-node-conv_1"));
    expect(screen.getByTestId("location")).toHaveTextContent("/canvas/c/conv_1?canvas=proj_a");
    expect(screen.getByRole("tab", { name: "Alpha" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("flow-node-conv_1")).toBeInTheDocument();
  });

  it("follows session selection and clears it when the conversation closes", () => {
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("first", 2), conversation("second", 1)]),
    );
    render(pageTree("/canvas"));
    fireEvent.click(screen.getByTestId("flow-node-first"));
    expect(screen.getByTestId("flow-node-first")).toHaveAttribute("data-selected", "true");
    const onNodesChange = flowProps.current!.onNodesChange as (changes: unknown[]) => void;
    act(() => onNodesChange([{ id: "first", type: "select", selected: false }]));
    expect(screen.getByTestId("flow-node-first")).toHaveAttribute("data-selected", "true");
    fireEvent.click(screen.getByTestId("flow-node-second"));
    expect(screen.getByTestId("flow-node-first")).toHaveAttribute("data-selected", "false");
    expect(screen.getByTestId("flow-node-second")).toHaveAttribute("data-selected", "true");
    fireEvent.click(screen.getByRole("button", { name: "Close session" }));
    expect(screen.getByTestId("flow-node-second")).toHaveAttribute("data-selected", "false");
  });

  it("restores the project and selected card through browser Back and Forward", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("main", 2), conversation("alpha", 1, { project_id: "proj_a" })]),
    );
    render(pageTree("/canvas"));
    fireEvent.click(screen.getByTestId("flow-node-main"));
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    fireEvent.click(screen.getByTestId("flow-node-alpha"));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/canvas$/);
    expect(screen.getByRole("tab", { name: "Main" })).toHaveAttribute("aria-selected", "true");
    fireEvent.click(screen.getByRole("button", { name: "Forward" }));
    expect(screen.getByRole("tab", { name: "Alpha" })).toHaveAttribute("aria-selected", "true");
    fireEvent.click(screen.getByRole("button", { name: "Forward" }));
    expect(screen.getByTestId("flow-node-alpha")).toHaveAttribute("data-selected", "true");
  });

  it("preserves a panned viewport when opening a session and revisiting a project", async () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("main", 2), conversation("alpha", 1, { project_id: "proj_a" })]),
    );
    render(pageTree("/canvas"));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(1));
    const viewport = { x: -80, y: 24, zoom: 0.75 };
    flowApi.getViewport.mockReturnValue(viewport);
    const onMoveEnd = flowProps.current!.onMoveEnd as (event: MouseEvent) => void;
    act(() => onMoveEnd(new MouseEvent("mouseup")));
    fireEvent.click(screen.getByTestId("flow-node-main"));
    expect(flowFitView).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(2));
    flowApi.getViewport.mockReturnValue({ x: 200, y: 100, zoom: 1 });
    fireEvent.click(screen.getByRole("tab", { name: "Main" }));
    await waitFor(() => expect(flowSetViewport).toHaveBeenLastCalledWith(viewport));
    expect(flowFitView).toHaveBeenCalledTimes(2);
  });

  it("refits an untouched board when returning after its cards changed", async () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    const rows = [conversation("main", 2), conversation("alpha", 1, { project_id: "proj_a" })];
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    const { rerender } = render(pageTree("/canvas"));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(1));
    flowApi.getViewport.mockReturnValue({ x: 100, y: 100, zoom: 1 });
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(2));

    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("new", 3), ...rows]),
    );
    rerender(pageTree("/canvas"));
    fireEvent.click(screen.getByRole("tab", { name: "Main" }));
    expect(screen.getByTestId("flow-node-new")).toBeInTheDocument();
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(3));
    expect(flowSetViewport).not.toHaveBeenCalled();
  });

  it("preserves a queued viewport when switching again before it is applied", async () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(
      projectsStub([...PROJECTS, { id: "proj_b", name: "Beta" }]),
    );
    const rows = [
      conversation("main", 3),
      conversation("alpha", 2, { project_id: "proj_a" }),
      conversation("beta", 1, { project_id: "proj_b" }),
    ];
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    render(pageTree("/canvas"));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(1));
    const mainViewport = { x: -80, y: 24, zoom: 0.75 };
    flowApi.getViewport.mockReturnValue(mainViewport);
    const onMoveEnd = () =>
      (flowProps.current!.onMoveEnd as (event: MouseEvent) => void)(new MouseEvent("mouseup"));
    act(onMoveEnd);
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(2));
    const alphaViewport = { x: 200, y: -100, zoom: 1.25 };
    flowApi.getViewport.mockReturnValue(alphaViewport);
    act(onMoveEnd);
    fireEvent.click(screen.getByRole("tab", { name: "Main" }));
    await waitFor(() => expect(flowSetViewport).toHaveBeenLastCalledWith(mainViewport));
    flowApi.getViewport.mockReturnValue(mainViewport);

    act(() => {
      fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
      fireEvent.click(screen.getByRole("tab", { name: "Beta" }));
    });
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    await waitFor(() => expect(flowSetViewport).toHaveBeenLastCalledWith(alphaViewport));
  });

  it("keeps a queued board centered when the pane resizes before its cards return", async () => {
    let notifyResize: () => void = () => {};
    let width = 1000;
    let height = 800;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      () => new DOMRect(0, 0, width, height),
    );
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: () => void) {
          notifyResize = callback;
        }
        observe() {}
        disconnect() {}
      },
    );
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    const rows = [conversation("main", 2), conversation("alpha", 1, { project_id: "proj_a" })];
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    const { rerender } = render(pageTree("/canvas"));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(1));
    flowApi.getViewport.mockReturnValue({ x: -80, y: 24, zoom: 0.75 });
    act(() =>
      (flowProps.current!.onMoveEnd as (event: MouseEvent) => void)(new MouseEvent("mouseup")),
    );
    fireEvent.click(screen.getByRole("tab", { name: "Alpha" }));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(2));
    flowApi.getViewport.mockReturnValue({ x: 200, y: -100, zoom: 1.25 });

    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows.slice(1)));
    rerender(pageTree("/canvas"));
    fireEvent.click(screen.getByRole("tab", { name: "Main" }));
    expect(flowSetViewport).not.toHaveBeenCalled();
    vi.useFakeTimers();
    width = 600;
    height = 600;
    act(() => {
      notifyResize();
      vi.advanceTimersByTime(100);
    });
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    rerender(pageTree("/canvas"));
    expect(flowSetViewport).toHaveBeenLastCalledWith({ x: -280, y: -76, zoom: 0.75 });
    expect(flowFitView).toHaveBeenCalledTimes(2);
  });

  it("keeps the panned center through successive resizes and hiding the pane", async () => {
    let notifyResize: () => void = () => {};
    let width = 1000;
    let height = 800;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      () => new DOMRect(0, 0, width, height),
    );
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback: () => void) {
          notifyResize = callback;
        }
        observe() {}
        disconnect() {}
      },
    );
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("first", 1)]),
    );
    render(pageTree("/canvas"));
    await waitFor(() => expect(flowFitView).toHaveBeenCalledTimes(1));
    let viewport = { x: -80, y: 24, zoom: 0.75 };
    flowApi.getViewport.mockImplementation(() => viewport);
    flowSetViewport.mockImplementation(async (next: typeof viewport) => {
      viewport = next;
      return true;
    });
    fireEvent.click(screen.getByTestId("flow-node-first"));
    vi.useFakeTimers();

    const resize = (nextWidth: number, nextHeight: number) => {
      width = nextWidth;
      height = nextHeight;
      act(() => {
        notifyResize();
        vi.advanceTimersByTime(100);
      });
    };

    resize(600, 600);
    expect(flowSetViewport).toHaveBeenLastCalledWith({ x: -280, y: -76, zoom: 0.75 });
    resize(800, 700);
    expect(flowSetViewport).toHaveBeenLastCalledWith({ x: -180, y: -26, zoom: 0.75 });
    resize(0, 0);
    expect(flowSetViewport).toHaveBeenCalledTimes(2);
    resize(1000, 800);
    expect(flowSetViewport).toHaveBeenLastCalledWith({ x: -80, y: 24, zoom: 0.75 });
    expect(flowFitView).toHaveBeenCalledTimes(1);
  });

  it("keeps the clicked card's selection while the session list churns", () => {
    const rows = [conversation("conv_keep", 2), conversation("conv_other", 1)];
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    const { rerender } = renderPage();

    fireEvent.click(screen.getByTestId("flow-node-conv_keep"));
    expect(screen.getByTestId("flow-node-conv_keep")).toHaveAttribute("data-selected", "true");

    // A refresh publishes a fresh array with identical data (the 30s poll,
    // a window-focus refresh): the selection must survive the node rebuild.
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub(rows.map((row) => ({ ...row }))),
    );
    rerender(pageTree());
    expect(screen.getByTestId("flow-node-conv_keep")).toHaveAttribute("data-selected", "true");

    // A live update to another session rebuilds the nodes too: still selected,
    // and the updated card does not steal the selection.
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([rows[0], { ...rows[1], title: "Retitled neighbor" }]),
    );
    rerender(pageTree());
    expect(screen.getByTestId("flow-node-conv_keep")).toHaveAttribute("data-selected", "true");
    expect(screen.getByTestId("flow-node-conv_other")).toHaveAttribute("data-selected", "false");
  });

  it("keeps the clicked card's selection through Reset layout", () => {
    const rows = [conversation("conv_keep", 2), conversation("conv_other", 1)];
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(sessionsStub(rows));
    renderPage();

    fireEvent.click(screen.getByTestId("flow-node-conv_keep"));
    expect(screen.getByTestId("flow-node-conv_keep")).toHaveAttribute("data-selected", "true");

    fireEvent.click(screen.getByRole("button", { name: "Reset layout" }));

    expect(screen.getByTestId("flow-node-conv_keep")).toHaveAttribute("data-selected", "true");
    expect(screen.getByTestId("flow-node-conv_other")).toHaveAttribute("data-selected", "false");
  });

  it("saves every card's spot once complete, so a moved card leaves the others in place", async () => {
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 2), conversation("conv_2", 1)]),
    );
    const { unmount } = renderPage();
    // Grid slots are saved as soon as the full list is known, not only after a drag.
    expect(readCanvasLayout(null)).toEqual({
      positions: { conv_1: { x: 0, y: 0 }, conv_2: { x: 320, y: 0 } },
    });
    const dragStop = flowProps.current?.onNodeDragStop as (
      event: MouseEvent,
      node: { id: string; position: { x: number; y: number } },
    ) => void;
    act(() => {
      dragStop(new MouseEvent("mouseup"), { id: "conv_1", position: { x: 960.4, y: 480.6 } });
    });
    expect(readCanvasLayout(null).positions).toEqual({
      conv_2: { x: 320, y: 0 },
      conv_1: { x: 960, y: 481 },
    });
    unmount();

    renderPage();
    await waitFor(() =>
      expect(screen.getByTestId("flow-node-conv_1")).toHaveAttribute("data-x", "960"),
    );
    expect(screen.getByTestId("flow-node-conv_1")).toHaveAttribute("data-y", "481");
    // The unmoved card keeps its slot instead of sliding into the vacated one.
    expect(screen.getByTestId("flow-node-conv_2")).toHaveAttribute("data-x", "320");
    // The restored layout is fitted like any other first paint.
    await waitFor(() => expect(flowFitView).toHaveBeenCalled());
  });

  it("does not save grid slots while the list is still loading", () => {
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 2)], {
        loadingMore: true,
        complete: false,
        networkConfirmed: false,
      }),
    );
    renderPage();
    expect(readCanvasLayout(null)).toEqual({ positions: {} });
  });

  it("does not prune positions while the complete list is only cached", () => {
    window.localStorage.setItem(
      canvasLayoutStorageKey(null),
      JSON.stringify({ version: 1, positions: { conv_cached_out: [11, 12], conv_1: [7, 7] } }),
    );
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 1)], { networkConfirmed: false }),
    );
    renderPage();
    expect(readCanvasLayout(null).positions).toEqual({
      conv_cached_out: { x: 11, y: 12 },
      conv_1: { x: 7, y: 7 },
    });
  });

  it("keeps unloaded sessions' saved spots when resetting a cached canvas", () => {
    window.localStorage.setItem(
      canvasLayoutStorageKey(null),
      JSON.stringify({
        version: 1,
        positions: { conv_cached_out: [11, 12], conv_1: [700, 700] },
      }),
    );
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 1)], { networkConfirmed: false }),
    );
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Reset layout" }));

    expect(readCanvasLayout(null).positions).toEqual({
      conv_cached_out: { x: 11, y: 12 },
      conv_1: { x: 0, y: 0 },
    });
  });

  it("resets only the active canvas's positions to grid slots", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub(PROJECTS));
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([
        conversation("conv_main", 2),
        conversation("conv_alpha", 1, { project_id: "proj_a" }),
      ]),
    );
    window.localStorage.setItem(
      canvasLayoutStorageKey(null),
      JSON.stringify({
        version: 1,
        positions: { conv_main: [900, 900], conv_alpha: [50, 50] },
      }),
    );
    renderPage();
    expect(screen.getByTestId("flow-node-conv_main")).toHaveAttribute("data-x", "900");

    fireEvent.click(screen.getByRole("button", { name: "Reset layout" }));

    expect(screen.getByTestId("flow-node-conv_main")).toHaveAttribute("data-x", "0");
    expect(readCanvasLayout(null).positions).toEqual({
      conv_alpha: { x: 50, y: 50 },
      conv_main: { x: 0, y: 0 },
    });
  });

  it("forgets saved spots of deleted sessions once the list is complete", () => {
    window.localStorage.setItem(
      canvasLayoutStorageKey(null),
      JSON.stringify({ version: 1, positions: { conv_gone: [1, 1], conv_1: [7, 7] } }),
    );
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 1)]),
    );
    renderPage();
    expect(readCanvasLayout(null).positions).toEqual({ conv_1: { x: 7, y: 7 } });
  });

  it("opens the Lead chat for a Factory project created from the tab strip", () => {
    renderPage();
    fireEvent.click(screen.getByRole("button", { name: "New Factory project" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/c/conv_lead");
  });

  it("selects a project created from the tab strip once the list includes it", () => {
    vi.mocked(conversationsHook.useProjects).mockReturnValue(projectsStub([]));
    const { rerender } = renderPage();
    fireEvent.click(screen.getByRole("button", { name: "New project" }));
    expect(screen.getByRole("tab", { name: "Main" })).toHaveAttribute("aria-selected", "true");

    vi.mocked(conversationsHook.useProjects).mockReturnValue(
      projectsStub([{ id: "proj_release", name: "Release" }]),
    );
    rerender(pageTree());
    expect(screen.getByRole("tab", { name: "Release" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("No sessions in Release")).toBeInTheDocument();
  });

  it("shows an initial error with retry, then a quiet banner once cards exist", () => {
    const refresh = vi.fn(async () => undefined);
    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([], {
        loaded: false,
        complete: false,
        networkConfirmed: false,
        error: "boom",
        refresh,
      }),
    );
    const { unmount } = renderPage();
    expect(screen.getByRole("alert")).toHaveTextContent("Canvas could not load");
    expect(screen.getByRole("alert")).toHaveTextContent("boom");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refresh).toHaveBeenCalled();
    unmount();

    vi.mocked(canvasSessions.useCanvasSessions).mockReturnValue(
      sessionsStub([conversation("conv_1", 1)], { error: "offline" }),
    );
    renderPage();
    expect(screen.getByTestId("flow-node-conv_1")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Refresh failed: offline");
  });
});
