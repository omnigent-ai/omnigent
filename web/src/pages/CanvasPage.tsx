/**
 * Canvas page (``/canvas``) — every top-level session as a draggable card on
 * a freeform React Flow surface, one canvas per project plus a **Main** canvas
 * for sessions outside any project.
 *
 * Built entirely from existing primitives, with no server surface of its own:
 *
 * - Sessions load through `useCanvasSessions`: the sidebar's cached rows paint
 *   at once, then the canonical list arrives in 1,000-row pages behind the
 *   header's "Loading sessions" spinner, and refreshes every 30 seconds and on
 *   window focus.
 * - Projects come from `useProjects`; the **+** tab reuses the sidebar's
 *   `NewProjectButton`, so creating a project here is the same
 *   `POST /v1/projects` the sidebar performs.
 * - Each card's pull request is the session's first linked PR as the server
 *   stores it (`Conversation.pull_request`), mapped by `usePullRequests`.
 * - Card positions live in localStorage (`canvasStorage.ts`), keyed by server
 *   identity and viewer; the server never learns the layout. Every card's spot
 *   is saved once the full list is known — grid slots included — so nothing
 *   moves on a reload, and cards snap to a `GRID_STEP` lattice while dragging.
 *   The view itself is not saved: every canvas opens fitted to its cards and
 *   stays fitted until the user pans or zooms by hand.
 * - The selected canvas lives in `?canvas=<id>` so a reload keeps the tab, and
 *   is remembered per server so coming back to `/canvas` reopens it.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import {
  applyNodeChanges,
  Background,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  type NodeChange,
  type Viewport,
} from "@xyflow/react";
import {
  Maximize2Icon,
  PlusIcon,
  RotateCcwIcon,
  TriangleAlertIcon,
  ZoomInIcon,
  ZoomOutIcon,
} from "lucide-react";
import {
  CARD_HEIGHT,
  CARD_WIDTH,
  GRID_STEP,
  MAIN_CANVAS_ID,
  mergeCanvasPositions,
  mergeSessionPositions,
  projectCanvasId,
  samePositions,
  sessionsOnCanvas,
  type CanvasPositions,
} from "@/canvas/canvasLayout";
import { useCanvasSessions } from "@/canvas/canvasSessions";
import { CANVAS_QUERY_PARAM, canvasLocation } from "@/canvas/canvasNavigation";
import {
  EMPTY_CANVAS_LAYOUT,
  readActiveCanvas,
  readCanvasLayout,
  withPosition,
  withPositions,
  writeActiveCanvas,
  writeCanvasLayout,
  type CanvasLayout,
} from "@/canvas/canvasStorage";
import { usePullRequests, type CanvasPullRequests } from "@/canvas/pullRequests";
import { SessionCard, type SessionCardNode } from "@/canvas/SessionCard";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useProjects, type Conversation, type ProjectSummary } from "@/hooks/useConversations";
import { useHosts } from "@/hooks/useHosts";
import { useViewerId } from "@/hooks/useViewerId";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { useProjectKanbanEnabled } from "@/lib/projectKanbanPreferences";
import { useNavigate, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { projectLeadLandingPath } from "@/projectHome/projectHomeNavigation";
import { NewProjectButton } from "@/shell/NewProjectButton";
import { ProjectRowIcon } from "@/shell/ProjectPicker";

import "@xyflow/react/dist/style.css";

const nodeTypes = { session: SessionCard };
const proOptions = { hideAttribution: true };
const FIT_VIEW = { padding: 0.2, maxZoom: 1 };
const SNAP_GRID: [number, number] = [GRID_STEP, GRID_STEP];
const MIN_ZOOM = 0.05;
const MAX_ZOOM = 2.5;
const RESIZE_REFIT_DELAY_MS = 100;
const EMPTY_PROJECTS: ProjectSummary[] = [];

const TAB_CLASS =
  "flex h-7 mobile-touch-target mobile-app:h-auto max-w-[200px] shrink-0 items-center gap-1.5 rounded-md px-2.5 text-ui text-muted-foreground transition-colors hover:bg-muted hover:text-foreground aria-selected:bg-brand-accent/10 aria-selected:text-foreground";
const CONTROL_CLASS =
  "flex size-7 mobile-touch-target items-center justify-center rounded-md border bg-card text-muted-foreground shadow-sm transition-colors hover:bg-accent hover:text-accent-foreground";

function sessionCountLabel(count: number): string {
  return count === 1 ? "1 session" : `${count} sessions`;
}

function CanvasControls({
  onZoom,
  onFit,
  onReset,
}: {
  onZoom: () => void;
  onFit: () => void;
  onReset: () => void;
}) {
  const { zoomIn, zoomOut } = useReactFlow();
  return (
    <div className="absolute bottom-3 left-3 z-10 flex flex-col gap-1">
      <button
        type="button"
        className={CONTROL_CLASS}
        onClick={() => {
          onZoom();
          void zoomIn({ duration: 200 });
        }}
        aria-label="Zoom in"
      >
        <ZoomInIcon className="size-4" />
      </button>
      <button
        type="button"
        className={CONTROL_CLASS}
        onClick={() => {
          onZoom();
          void zoomOut({ duration: 200 });
        }}
        aria-label="Zoom out"
      >
        <ZoomOutIcon className="size-4" />
      </button>
      <button type="button" className={CONTROL_CLASS} onClick={onFit} aria-label="Fit view">
        <Maximize2Icon className="size-4" />
      </button>
      <button
        type="button"
        className={CONTROL_CLASS}
        onClick={onReset}
        aria-label="Reset layout"
        title="Reset layout"
      >
        <RotateCcwIcon className="size-4" />
      </button>
    </div>
  );
}

function CanvasSurface({ selectedSessionId }: { selectedSessionId?: string | null }) {
  const navigate = useNavigate();
  const projectKanban = useProjectKanbanEnabled();
  const [searchParams, setSearchParams] = useSearchParams();
  const { trackClick } = useOmnigentAnalytics();
  const { fitView, getViewport, setViewport } = useReactFlow();
  const viewerId = useViewerId();
  const { sessions, loaded, loadingMore, networkConfirmed, error, refresh } = useCanvasSessions();
  const projectsQuery = useProjects();
  const projects = projectsQuery.data ?? EMPTY_PROJECTS;
  const { data: hosts = [], isLoading: hostsLoading } = useHosts();
  const defaultProjectHostId = hosts.find((host) => host.status === "online")?.host_id ?? null;

  const [nodes, setNodes] = useState<SessionCardNode[]>([]);
  // The URL names the canvas; without it, reopen the viewer's last selection
  // once identity is known. Never hydrate an authenticated view from the
  // anonymous storage slot while embedded identity is still resolving.
  const [activeCanvas, setActiveCanvas] = useState(
    () =>
      searchParams.get(CANVAS_QUERY_PARAM) ??
      (viewerId === null ? MAIN_CANVAS_ID : (readActiveCanvas(viewerId) ?? MAIN_CANVAS_ID)),
  );
  const [storageWarning, setStorageWarning] = useState<string | null>(null);
  // False until the restored layout has been fitted once; the flow surface
  // stays hidden until then so a reload never paints the default grid.
  const [viewRestored, setViewRestored] = useState(false);
  const activeCanvasRef = useRef(activeCanvas);
  const previousCanvasParam = useRef(searchParams.get(CANVAS_QUERY_PARAM));
  const activeCanvasViewerRef = useRef(viewerId);
  const userSelectedCanvasRef = useRef(false);
  // Loaded per viewer (the store is keyed by server and user) in the positions
  // effect below, so identity resolving after mount swaps in the right layout.
  const layoutRef = useRef<CanvasLayout>(EMPTY_CANVAS_LAYOUT);
  const layoutViewerRef = useRef<string | null | undefined>(undefined);
  // Live positions for every session, including unsaved grid slots.
  const positionsRef = useRef<CanvasPositions>({});
  // Preserve the view after the user pans, zooms, or opens a card.
  // Fit and Reset explicitly release that preference.
  const viewportDirtyRef = useRef(false);
  const viewportsRef = useRef(new Map<string, { viewport: Viewport; dirty: boolean }>());
  const pendingViewportRef = useRef<Viewport | null>(null);
  // The card set the view was last fitted to; a different set refits.
  const fittedKeyRef = useRef<string | null>(null);
  // Revealed for an empty/failed load; re-hide if content later arrives unfit.
  const revealedEmptyRef = useRef(false);
  // Bumped per fit so a superseded fit's resolution cannot reveal a newer view.
  const fitGenerationRef = useRef(0);
  const pendingProjectNameRef = useRef<string | null>(null);
  const flowContainerRef = useRef<HTMLDivElement>(null);
  const aliveRef = useRef(true);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  const visibleSessions = useMemo(
    () => sessionsOnCanvas(sessions, activeCanvas, projects, viewerId),
    [sessions, activeCanvas, projects, viewerId],
  );
  const pullRequests = usePullRequests(visibleSessions);
  const activeProject = useMemo(
    () => projects.find((project) => projectCanvasId(project) === activeCanvas) ?? null,
    [projects, activeCanvas],
  );

  const persist = useCallback(
    (layout: CanvasLayout) => {
      layoutRef.current = layout;
      try {
        writeCanvasLayout(layout, viewerId);
        if (aliveRef.current) setStorageWarning(null);
      } catch {
        if (aliveRef.current) setStorageWarning("Canvas layout could not be saved.");
      }
    },
    [viewerId],
  );

  const fitCanvas = useCallback(
    (duration = 0) => {
      viewportDirtyRef.current = false;
      // A later fit supersedes this one; ignore the stale resolution so a
      // canvas switch mid-fit cannot reveal the new view before it is fitted.
      const generation = (fitGenerationRef.current += 1);
      // fitView resolves once the fitted viewport is applied, so the revealed
      // frame is already the restored view. Reveal on failure too: a lost fit
      // must cost a flash, never an invisible canvas.
      const reveal = () => {
        if (aliveRef.current && generation === fitGenerationRef.current) {
          setViewRestored(true);
        }
      };
      void fitView({ ...FIT_VIEW, duration }).then(reveal, reveal);
    },
    [fitView],
  );

  const markViewportDirty = useCallback(() => {
    viewportDirtyRef.current = true;
  }, []);

  /** The next card set gets a fresh fit, even if the user had panned this one. */
  const scheduleFit = useCallback(() => {
    viewportDirtyRef.current = false;
    fittedKeyRef.current = null;
    pendingViewportRef.current = null;
  }, []);

  const prepareCanvasViewport = useCallback(
    (canvasId: string) => {
      viewportsRef.current.set(activeCanvasRef.current, {
        viewport: pendingViewportRef.current ?? getViewport(),
        dirty: viewportDirtyRef.current,
      });
      const remembered = viewportsRef.current.get(canvasId);
      pendingViewportRef.current = remembered?.dirty ? remembered.viewport : null;
      viewportDirtyRef.current = remembered?.dirty ?? false;
      fittedKeyRef.current = null;
    },
    [getViewport],
  );

  const openSession = useCallback(
    (sessionId: string) => {
      trackClick("canvas.open-session");
      viewportDirtyRef.current = true;
      navigate(canvasLocation(activeCanvasRef.current, sessionId));
    },
    [navigate, trackClick],
  );

  const nodesFor = useCallback(
    (
      items: readonly Conversation[],
      positions: CanvasPositions,
      requests: CanvasPullRequests,
    ): SessionCardNode[] =>
      items.map((session) => ({
        id: session.id,
        type: "session",
        position: positions[session.id],
        // Fixed card size so fit-to-view can measure cards that are not rendered
        // yet (onlyRenderVisibleElements draws only the ones in view).
        initialWidth: CARD_WIDTH,
        initialHeight: CARD_HEIGHT,
        data: {
          conversation: session,
          pullRequest: requests[session.id] ?? null,
          onOpen: openSession,
        },
        selectable: true,
        focusable: false,
        ...(selectedSessionId !== undefined ? { selected: session.id === selectedSessionId } : {}),
      })),
    [openSession, selectedSessionId],
  );

  // Unplaced cards get grid slots whenever the session or project set changes.
  // When the viewer changes (identity resolving after mount), reload that
  // viewer's saved layout and lay everything out again from it. Declared before
  // the node rebuild below so it runs first in the same commit.
  useEffect(() => {
    if (layoutViewerRef.current !== viewerId) {
      layoutViewerRef.current = viewerId;
      layoutRef.current = readCanvasLayout(viewerId);
      positionsRef.current = {};
    }
    positionsRef.current = mergeCanvasPositions(
      sessions,
      projects,
      { ...layoutRef.current.positions, ...positionsRef.current },
      viewerId,
    );
    // Once the full list is known, save every card's spot, grid slots included,
    // so unmoved cards stay put on the next load; spots of deleted sessions go.
    if (
      networkConfirmed &&
      projectsQuery.data !== undefined &&
      !samePositions(layoutRef.current.positions, positionsRef.current)
    ) {
      persist(withPositions(layoutRef.current, positionsRef.current));
    }
  }, [networkConfirmed, persist, projects, projectsQuery.data, sessions, viewerId]);

  // Selection lives on the node objects, and the session list publishes a
  // fresh array on every poll, focus refresh, and streamed update — so every
  // rebuild must carry the clicked card's selection over or it flickers away.
  const rebuildNodes = useCallback(
    (items: readonly Conversation[], positions: CanvasPositions, requests: CanvasPullRequests) => {
      setNodes((current) => {
        const selectedIds = new Set(current.filter((node) => node.selected).map((node) => node.id));
        return nodesFor(items, positions, requests).map((node) =>
          selectedSessionId === undefined && selectedIds.has(node.id)
            ? { ...node, selected: true }
            : node,
        );
      });
    },
    [nodesFor, selectedSessionId],
  );

  // Cards follow the active canvas; drags update the node state directly and
  // land in positionsRef on drop, so rebuilding here never loses a move.
  useEffect(() => {
    rebuildNodes(visibleSessions, positionsRef.current, pullRequests);
  }, [rebuildNodes, visibleSessions, pullRequests]);

  // Keep every card in view until the user pans or zooms by hand: first paint,
  // tab switches, cards arriving while loading, and Reset layout. Keyed on the
  // card set so status-only updates never move the view. Runs after the flow
  // has adopted the new nodes (its store update is a child effect).
  useEffect(() => {
    // The first render carries an empty node list; wait for real cards.
    if (!loaded || nodes.length === 0) return;
    if (
      nodes.length !== visibleSessions.length ||
      nodes.some((node, i) => node.id !== visibleSessions[i].id)
    )
      return;
    const key = `${activeCanvas}:${nodes.map((node) => node.id).join("\n")}`;
    if (key === fittedKeyRef.current) return;
    fittedKeyRef.current = key;
    if (pendingViewportRef.current) {
      void setViewport(pendingViewportRef.current);
      pendingViewportRef.current = null;
      return;
    }
    if (!viewportDirtyRef.current) fitCanvas();
  }, [activeCanvas, fitCanvas, loaded, nodes, setViewport, visibleSessions]);

  // An empty canvas has no layout to restore, so reveal once sessions and
  // projects settle. If cards then arrive (e.g. a retry after an empty
  // failure), re-hide until their first fit so they never paint unfitted.
  useLayoutEffect(() => {
    if (visibleSessions.length > 0) {
      if (revealedEmptyRef.current && !viewportDirtyRef.current) {
        revealedEmptyRef.current = false;
        // Clear the fitted key so a returning, already-fitted card set still
        // refits; otherwise the fit effect early-outs and the re-hidden
        // surface would stay hidden forever.
        fittedKeyRef.current = null;
        // Invalidate any in-flight fit so its resolution cannot re-reveal early.
        fitGenerationRef.current += 1;
        setViewRestored(false);
      }
      return;
    }
    const sessionsSettled = networkConfirmed || error !== null;
    const projectsSettled = projectsQuery.data !== undefined || projectsQuery.isError;
    if (sessionsSettled && projectsSettled) {
      revealedEmptyRef.current = true;
      setViewRestored(true);
    }
  }, [error, networkConfirmed, projectsQuery.data, projectsQuery.isError, visibleSessions]);

  // React 18's JSX has no `inert` prop; set the attribute directly so the
  // invisible surface is not tabbable or read by assistive tech. `loaded`
  // dependency applies the attribute when the container first mounts.
  useLayoutEffect(() => {
    if (!loaded) return;
    flowContainerRef.current?.toggleAttribute("inert", !viewRestored);
  }, [loaded, viewRestored]);

  // Mirror the selected canvas into the URL; Main keeps the URL clean.
  const writeCanvasParam = useCallback(
    (canvasId: string) => {
      setSearchParams(
        (current) => {
          const next = new URLSearchParams(current);
          if (canvasId === MAIN_CANVAS_ID) next.delete(CANVAS_QUERY_PARAM);
          else next.set(CANVAS_QUERY_PARAM, canvasId);
          return next;
        },
        { replace: true },
      );
    },
    [setSearchParams],
  );

  // Identity can resolve after mount. A bare visit then restores that viewer's
  // canvas; an explicit URL or a tab picked meanwhile keeps precedence.
  useEffect(() => {
    if (activeCanvasViewerRef.current === viewerId) return;
    activeCanvasViewerRef.current = viewerId;
    if (searchParams.has(CANVAS_QUERY_PARAM) || userSelectedCanvasRef.current) return;
    const remembered = readActiveCanvas(viewerId) ?? MAIN_CANVAS_ID;
    activeCanvasRef.current = remembered;
    setActiveCanvas(remembered);
    scheduleFit();
  }, [scheduleFit, searchParams, viewerId]);

  // Remember valid deep links and restore saved projects on bare visits.
  // Run before the history effect updates previousCanvasParam, so Back to Main wins.
  useEffect(() => {
    if (
      !searchParams.has(CANVAS_QUERY_PARAM) &&
      previousCanvasParam.current === null &&
      activeCanvas !== MAIN_CANVAS_ID
    ) {
      writeCanvasParam(activeCanvas);
    }
    if (
      viewerId !== null &&
      activeCanvasRef.current === activeCanvas &&
      projectsQuery.data !== undefined &&
      (activeCanvas === MAIN_CANVAS_ID ||
        projects.some((project) => projectCanvasId(project) === activeCanvas))
    ) {
      writeActiveCanvas(activeCanvas, viewerId);
    }
  }, [activeCanvas, projects, projectsQuery.data, searchParams, viewerId, writeCanvasParam]);

  const selectCanvas = useCallback(
    (canvasId: string) => {
      if (activeCanvasRef.current === canvasId) return;
      trackClick("canvas.tab");
      userSelectedCanvasRef.current = true;
      prepareCanvasViewport(canvasId);
      activeCanvasRef.current = canvasId;
      setActiveCanvas(canvasId);
      writeCanvasParam(canvasId);
    },
    [prepareCanvasViewport, trackClick, writeCanvasParam],
  );

  // Back/Forward can select a different board without unmounting this surface.
  useEffect(() => {
    const value = searchParams.get(CANVAS_QUERY_PARAM);
    if (value === previousCanvasParam.current) return;
    previousCanvasParam.current = value;
    const canvasId = value ?? MAIN_CANVAS_ID;
    if (canvasId === activeCanvasRef.current) return;
    prepareCanvasViewport(canvasId);
    activeCanvasRef.current = canvasId;
    setActiveCanvas(canvasId);
  }, [prepareCanvasViewport, searchParams]);

  // A project canvas whose project was deleted (or a stale URL) falls back to Main.
  useEffect(() => {
    if (projectsQuery.data === undefined) return;
    const available = new Set([MAIN_CANVAS_ID, ...projects.map(projectCanvasId)]);
    for (const canvasId of viewportsRef.current.keys()) {
      if (!available.has(canvasId)) viewportsRef.current.delete(canvasId);
    }
    if (available.has(activeCanvas)) return;
    activeCanvasRef.current = MAIN_CANVAS_ID;
    setActiveCanvas(MAIN_CANVAS_ID);
    writeCanvasParam(MAIN_CANVAS_ID);
    scheduleFit();
  }, [activeCanvas, projects, projectsQuery.data, scheduleFit, writeCanvasParam]);

  // A project created from the tab strip is selected once the list includes it.
  useEffect(() => {
    const name = pendingProjectNameRef.current;
    if (name === null) return;
    const project = projects.find((candidate) => candidate.name === name);
    if (!project) return;
    pendingProjectNameRef.current = null;
    selectCanvas(projectCanvasId(project));
  }, [projects, selectCanvas]);

  // Preserve the logical center when the split changes size. Hidden panes
  // retain their last visible dimensions for focus and narrow-screen returns.
  useEffect(() => {
    const container = flowContainerRef.current;
    if (!container || typeof ResizeObserver === "undefined") return;
    let previous = container.getBoundingClientRect();
    let timer: ReturnType<typeof setTimeout> | null = null;
    const observer = new ResizeObserver(() => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => {
        const next = container.getBoundingClientRect();
        if (!next.width || !next.height) return;
        if (loaded && viewportDirtyRef.current && previous.width && previous.height) {
          const viewport = pendingViewportRef.current ?? getViewport();
          const centered = {
            ...viewport,
            x: viewport.x + (next.width - previous.width) / 2,
            y: viewport.y + (next.height - previous.height) / 2,
          };
          if (pendingViewportRef.current) pendingViewportRef.current = centered;
          else void setViewport(centered);
        } else if (loaded && viewRestored && !viewportDirtyRef.current) {
          // Re-fit only an already-restored view; the initial reveal is owned by
          // the fit and empty-settle effects, never a resize over empty content.
          fitCanvas();
        }
        previous = next;
      }, RESIZE_REFIT_DELAY_MS);
    });
    observer.observe(container);
    return () => {
      if (timer) clearTimeout(timer);
      observer.disconnect();
    };
  }, [fitCanvas, getViewport, loaded, setViewport, viewRestored]);

  const onNodesChange = useCallback(
    (changes: NodeChange<SessionCardNode>[]) => {
      // In the split view the open session owns selection, even when panning
      // the board or dragging a different card.
      const applicable =
        selectedSessionId === undefined
          ? changes
          : changes.filter((change) => change.type !== "select");
      setNodes((current) => applyNodeChanges(applicable, current));
    },
    [selectedSessionId],
  );

  const onNodeDragStop = useCallback(
    (_event: MouseEvent | TouchEvent, node: SessionCardNode) => {
      const position = { x: Math.round(node.position.x), y: Math.round(node.position.y) };
      positionsRef.current = { ...positionsRef.current, [node.id]: position };
      persist(withPosition(layoutRef.current, node.id, position));
    },
    [persist],
  );

  // A null event is a programmatic move (a fit), not the user's own view.
  const onMoveEnd = useCallback((event: MouseEvent | TouchEvent | null, _viewport: Viewport) => {
    if (event !== null) viewportDirtyRef.current = true;
  }, []);

  const resetLayout = useCallback(() => {
    trackClick("canvas.reset-layout");
    const ids = visibleSessions.map((session) => session.id);
    const removed = new Set(ids);
    // A cached session list can be stale until the network confirms it. Start
    // from the persisted map so resetting the visible canvas cannot discard
    // saved spots for sessions that have not appeared yet.
    const currentPositions = { ...layoutRef.current.positions, ...positionsRef.current };
    const kept = Object.fromEntries(
      Object.entries(currentPositions).filter(([id]) => !removed.has(id)),
    ) as CanvasPositions;
    positionsRef.current = { ...kept, ...mergeSessionPositions(visibleSessions, {}) };
    scheduleFit();
    rebuildNodes(visibleSessions, positionsRef.current, pullRequests);
    persist(withPositions(layoutRef.current, positionsRef.current));
  }, [persist, pullRequests, rebuildNodes, scheduleFit, trackClick, visibleSessions]);

  const newSession = () => {
    trackClick("canvas.new-session");
    const params = new URLSearchParams({ [CANVAS_QUERY_PARAM]: activeCanvas });
    if (activeProject) params.set("project", activeProject.name);
    navigate({ pathname: "/", search: `?${params.toString()}` });
  };

  if (!loaded) {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center" data-testid="canvas-page">
        {error ? (
          <div role="alert" className="flex flex-col items-center gap-2 p-6 text-center">
            <TriangleAlertIcon aria-hidden className="size-5 text-muted-foreground" />
            <strong className="font-medium">Canvas could not load</strong>
            <span className="text-ui text-muted-foreground">{error}</span>
            <Button variant="outline" size="sm" className="mt-2" onClick={() => void refresh()}>
              Retry
            </Button>
          </div>
        ) : (
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading Canvas" />
        )}
      </div>
    );
  }

  const emptyState = visibleSessions.length === 0 && (
    <div className="pointer-events-none absolute inset-0 z-[5] flex items-center justify-center p-6 text-center text-muted-foreground">
      <strong className="font-medium text-foreground">
        {activeProject
          ? `No sessions in ${activeProject.name}`
          : projects.length > 0
            ? "No sessions outside projects"
            : "No sessions"}
      </strong>
    </div>
  );

  return (
    <div
      className="flex min-h-0 flex-1 flex-col"
      data-testid="canvas-page"
      style={{
        paddingTop: "calc(var(--omnigent-header-height) + var(--omnigent-inset-top))",
        paddingBottom: "var(--omnigent-inset-bottom)",
      }}
    >
      {/* Keep the mobile menu's space reserved while the sidebar overlays it. */}
      <header className="canvas-page-heading flex items-start justify-between gap-4 px-6 pt-2 max-md:pt-3 max-md:pl-16">
        <div>
          <h1 className="text-2xl font-semibold">Canvas</h1>
          <div className="flex items-center gap-1.5 text-ui text-muted-foreground">
            <span>{sessionCountLabel(visibleSessions.length)}</span>
            {loadingMore && <Spinner className="size-3.5" aria-label="Loading sessions" />}
          </div>
        </div>
      </header>
      <nav
        aria-label="Canvases"
        className="flex items-center gap-2 overflow-x-auto px-6 py-3 [scrollbar-width:thin]"
      >
        <div role="tablist" className="flex gap-1">
          <button
            type="button"
            role="tab"
            className={TAB_CLASS}
            aria-selected={activeCanvas === MAIN_CANVAS_ID}
            onClick={() => selectCanvas(MAIN_CANVAS_ID)}
          >
            Main
          </button>
          {projects.map((project) => {
            const canvasId = projectCanvasId(project);
            return (
              <button
                key={canvasId}
                type="button"
                role="tab"
                className={TAB_CLASS}
                aria-selected={activeCanvas === canvasId}
                title={project.name}
                onClick={() => selectCanvas(canvasId)}
              >
                <ProjectRowIcon icon={project.icon} />
                <span className="truncate">{project.name}</span>
              </button>
            );
          })}
        </div>
        <NewProjectButton
          hostId={defaultProjectHostId}
          hosts={hosts}
          hostsLoading={hostsLoading}
          onCreated={(name, { id, factory, leadSessionId }) => {
            const path = factory && projectLeadLandingPath(name, id, leadSessionId, projectKanban);
            if (path) void navigate(path);
            else pendingProjectNameRef.current = name;
          }}
        />
      </nav>
      {error && (
        <div
          role="alert"
          className="mx-6 mb-3 rounded-md border px-3 py-2 text-ui text-muted-foreground"
        >
          Refresh failed: {error}
        </div>
      )}
      {storageWarning && (
        <div
          role="status"
          className="mx-6 mb-3 rounded-md border px-3 py-2 text-ui text-muted-foreground"
        >
          {storageWarning}
        </div>
      )}
      <div
        ref={flowContainerRef}
        // Hidden (layout intact so the flow can measure and fit) until the
        // restored view is in place. Opacity, not visibility: React Flow sets
        // inline `visibility: visible` on nodes, overriding an inherited hidden.
        className={cn(
          "canvas-flow relative min-h-0 min-w-0 flex-1 border-t",
          !viewRestored && "pointer-events-none opacity-0",
        )}
        data-testid="canvas-flow"
      >
        <ReactFlow<SessionCardNode>
          nodes={nodes}
          nodeTypes={nodeTypes}
          onNodesChange={onNodesChange}
          onNodeDragStop={onNodeDragStop}
          onNodeClick={(_event, node) => openSession(node.id)}
          onMoveEnd={onMoveEnd}
          nodesDraggable
          nodesConnectable={false}
          elementsSelectable
          nodesFocusable={false}
          zoomOnDoubleClick={false}
          panOnScroll
          nodeDragThreshold={3}
          snapToGrid
          snapGrid={SNAP_GRID}
          onlyRenderVisibleElements
          minZoom={MIN_ZOOM}
          maxZoom={MAX_ZOOM}
          proOptions={proOptions}
        >
          {visibleSessions.length > 0 && (
            <Background gap={GRID_STEP} color="var(--border)" bgColor="var(--background)" />
          )}
          <CanvasControls
            onZoom={markViewportDirty}
            onFit={() => fitCanvas(200)}
            onReset={resetLayout}
          />
        </ReactFlow>
        {emptyState}
        <Button
          type="button"
          size="icon-lg"
          aria-label="New session"
          title="New session"
          data-testid="canvas-new-session"
          className={cn(
            "absolute bottom-6 right-6 z-10 size-12 rounded-full bg-brand-accent text-white shadow-lg",
            "hover:bg-brand-accent/90",
          )}
          onClick={newSession}
        >
          <PlusIcon className="size-5" />
        </Button>
      </div>
    </div>
  );
}

export function CanvasPage({ selectedSessionId }: { selectedSessionId?: string | null }) {
  return (
    <ReactFlowProvider>
      <CanvasSurface selectedSessionId={selectedSessionId} />
    </ReactFlowProvider>
  );
}
