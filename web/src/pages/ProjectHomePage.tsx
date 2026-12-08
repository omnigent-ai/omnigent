import { ProjectRules } from "@/projectHome/ProjectRules";
import { usePendingMandateProposals } from "@/projectHome/ProjectMandateDialog";
import { useCallback, useEffect, useRef, useState, type KeyboardEvent } from "react";
import { PageScroll } from "@/components/PageScroll";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useIsPhoneViewport } from "@/hooks/useIsPhoneViewport";
import { useResizablePanel } from "@/hooks/useResizablePanel";
import { isKeyOwningOverlayOpen } from "@/lib/hotkeys";
import {
  Link,
  useLocation,
  useNavigate,
  useParams,
  useReplaceSearchParams,
  useSearchParams,
} from "@/lib/routing";
import { Button } from "@/components/ui/button";
import { Separator } from "@/components/ui/separator";
import { Spinner } from "@/components/ui/spinner";
import { useProjects, type ProjectSummary as ProjectListEntry } from "@/hooks/useConversations";
import { useViewerId } from "@/hooks/useViewerId";
import { projectRef, resolveProjectRef } from "@/projectHome/projectRoute";
import { cn } from "@/lib/utils";
import {
  ProjectEditStagesButton,
  projectNewSessionPath,
  useProjectBoardSearch,
  useProjectBoardSearchStore,
  useProjectComposerStore,
} from "@/projectHome/ProjectHomeHeader";
import {
  closedPanelSearch,
  PROJECT_PANEL_PERSONA_PARAM,
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_SUMMARY_TAB,
  PROJECT_RULES_TAB,
  type ProjectHomeView,
  projectHomeView,
  PROJECT_BOARD_TAB,
  PROJECT_TAB_PARAM,
  isLegacyOrchestratorLink,
  projectHomePath,
  opensTicketPage,
  returnsOnTicketClose,
  ticketPanelSearch,
  ticketSelectionIds,
} from "@/projectHome/projectHomeNavigation";
import { FactoryProjectGate } from "@/projectHome/FactoryTicketBoard";
import { useFactoryProject } from "@/projectHome/useFactoryProject";
import { ProjectKanbanBoard } from "@/projectHome/ProjectKanbanBoard";
import { ProjectSessionPanel } from "@/projectHome/ProjectSessionPanel";
import { ProjectTicketBoard } from "@/projectHome/ProjectTicketBoard";
import { useMarkProjectTicketsSeen, useNewTicketsOnOpen } from "@/projectHome/projectTicketsSeen";
import { ProjectTicketPanel } from "@/projectHome/ProjectTicketPanel";
import {
  ProjectOrchestrator,
  ProjectPersonaChat,
  teamMemberCharter,
} from "@/projectHome/ProjectOrchestrator";
import { useProjectIdentities } from "@/projectHome/useProjectIdentities";
import { ProjectFileViewerHost } from "@/projectHome/ProjectFileViewer";
import {
  ProjectHomePageView,
  useProjectHomeFile,
  useProjectHomeSetting,
} from "@/projectHome/projectHomeFile";
import { ProjectHeaderHost } from "@/projectHome/ProjectHeaderPortal";
import { ProjectSidebar } from "@/projectHome/ProjectSidebar";
import { ProjectBoardActions } from "@/projectHome/ProjectBoardActions";
import { usePhoneHeaderBack } from "@/shell/phoneHeaderBack";
import { ProjectHomeTabs, ProjectSummary } from "@/projectHome/ProjectSummary";
import {
  TicketBoardRequesterFilter,
  useBoardRequesterFilter,
} from "@/projectHome/TicketBoardRequesterFilter";
import { BoardGroupMenu } from "@/projectHome/BoardGroupMenu";
import { useBoardGrouping } from "@/projectHome/boardGrouping";
import { useProjectTicketsEnabled, useTicketProject } from "@/projectHome/useProjectTickets";
import {
  TicketSearchBox,
  TicketSearchResults,
  useSettledTicketSearch,
  useTicketSearchEnabled,
} from "@/projectHome/ProjectTicketSearch";
import {
  boardCardFilter,
  type BoardCardFilter,
  useBoardCardIds,
  withBoardCardFilter,
} from "@/projectHome/boardCardFilter";
import { useNow } from "@/hooks/useNow";
import { NewChatLandingScreen } from "@/shell/NewChatDialog";
import { OutdatedHostBanner } from "@/projectHome/OutdatedHostBanner";
import { ProjectTransferBanner } from "@/shell/ProjectTransfer";
import { useProjectAgentSession } from "@/projectHome/useProjectAgentSession";

const SESSION_PANEL_DEFAULT_WIDTH_VW = 40;
const SESSION_PANEL_MIN_WIDTH_PX = 360;
// The page frame never scrolls; only the views inside it do. A hidden frame would still move
// when a jump inside a panel, such as to a ticket's new activity, reaches past it.
const PAGE_FRAME_CLASS = "overflow-clip";

/**
 * Tickets are the project home; the saved orchestrator can open beside them.
 * A Factory project shows its ticket board instead.
 *
 * The path names the project by ID; an older link by name still opens it, and moves to
 * the ID once the name picks out one project.
 */
export function ProjectHomePage({ orchestrator = false }: { orchestrator?: boolean }) {
  const { projectName: routeRef = "" } = useParams<{ projectName: string }>();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const projects = useProjects();
  const match = projects.data ? resolveProjectRef(projects.data, routeRef) : null;
  const routed = match?.kind === "found" ? match.project : null;
  const redirectId = match?.kind === "found" && match.byName ? match.project.id : null;
  const search = searchParams.size ? `?${searchParams}` : "";
  useEffect(() => {
    if (redirectId === null) return;
    const suffix = orchestrator ? "/orchestrator" : "";
    navigate(`${projectHomePath(redirectId)}${suffix}${search}`, { replace: true });
  }, [redirectId, orchestrator, search, navigate]);
  // A cached list can predate a share or a new project, so check once more before "not found".
  const missing = match?.kind === "missing";
  const recheckStarted = useRef<string | null>(null);
  const [recheckedRef, setRecheckedRef] = useState<string | null>(null);
  const { refetch } = projects;
  useEffect(() => {
    if (!missing || recheckStarted.current === routeRef) return;
    recheckStarted.current = routeRef;
    void refetch().finally(() => setRecheckedRef(routeRef));
  }, [missing, routeRef, refetch]);

  if (match?.kind === "ambiguous")
    return <ProjectNameChooser name={routeRef} matches={match.matches} search={search} />;
  if (match?.kind === "missing")
    return (
      <MissingProjectRoute
        projectName={routeRef}
        orchestrator={orchestrator}
        checking={projects.isFetching || recheckedRef !== routeRef}
      />
    );
  return (
    <ProjectHomeBoard
      orchestrator={orchestrator}
      projectName={routed?.name ?? routeRef}
      linkRef={routed ? projectRef(routed) : routeRef}
    />
  );
}

/**
 * A name the project list doesn't have. A Factory project shared with the viewer is not in
 * that list, so its shared lookup decides; only a name neither finds is not found.
 */
function MissingProjectRoute({
  projectName,
  orchestrator,
  checking,
}: {
  projectName: string;
  orchestrator: boolean;
  checking: boolean;
}) {
  const shared = useFactoryProject(projectName);
  if (shared.pending || shared.projectId !== null || shared.error !== null)
    return (
      <ProjectHomeBoard
        orchestrator={orchestrator}
        projectName={projectName}
        linkRef={projectName}
      />
    );
  return checking ? (
    <div className="flex flex-1 items-center justify-center">
      <Spinner aria-label="Loading project" />
    </div>
  ) : (
    <ProjectNotFound />
  );
}

/** The project a link names doesn't exist, or isn't shared with the viewer. */
function ProjectNotFound() {
  return (
    <div className="flex flex-1 items-center justify-center px-6">
      <div className="flex max-w-sm flex-col items-center gap-3 text-center" role="alert">
        <h1 className="font-medium text-foreground text-lg">Project not found</h1>
        <p className="text-muted-foreground text-ui">
          It may have been deleted, or it isn&apos;t shared with you. Ask its owner to add you.
        </p>
        <Button asChild variant="outline">
          <Link to="/">Back to home</Link>
        </Button>
      </div>
    </div>
  );
}

/** An older link names a project by a name several of the viewer's projects share. */
function ProjectNameChooser({
  name,
  matches,
  search,
}: {
  name: string;
  matches: readonly ProjectListEntry[];
  search: string;
}) {
  const viewerId = useViewerId();
  return (
    <div className="flex flex-1 items-center justify-center px-6">
      <div className="flex max-w-sm flex-col items-center gap-3 text-center">
        <h1 className="font-medium text-foreground text-lg">
          Several projects are called “{name}”
        </h1>
        <p className="text-muted-foreground text-ui">Choose the one this link is for.</p>
        <ul className="flex w-full flex-col gap-2" data-testid="project-name-chooser">
          {matches.map((project) => (
            <li key={projectRef(project)}>
              <Button asChild variant="outline" className="w-full justify-between">
                <Link to={`${projectHomePath(projectRef(project))}${search}`}>
                  <span className="truncate">{project.name}</span>
                  <span className="text-muted-foreground">
                    {project.owner_user_id == null || project.owner_user_id === viewerId
                      ? "Yours"
                      : `Owned by ${project.owner_user_id}`}
                  </span>
                </Link>
              </Button>
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}

/**
 * Every project shows the project home and its board, Factory projects included. A server
 * without that board shows a Factory project's ticket board as main has it.
 */
function ProjectHomeBoard({
  orchestrator,
  projectName,
  linkRef,
}: {
  orchestrator: boolean;
  projectName: string;
  linkRef: string;
}) {
  const isMobile = useIsMobileViewport();
  const factory = useFactoryProject(projectName);
  const projectBoard = useProjectTicketsEnabled();
  const composerOpen =
    useProjectComposerStore((state) => state.open) && !isMobile && factory.canCreateSession;
  const setComposerOpen = useProjectComposerStore((state) => state.setOpen);
  useEffect(() => () => setComposerOpen(false), [setComposerOpen]);
  const searchQuery = useProjectBoardSearchStore((state) => state.query);
  const setSearchQuery = useProjectBoardSearchStore((state) => state.setQuery);
  // Each project starts unfiltered.
  useEffect(() => () => setSearchQuery(""), [projectName, setSearchQuery]);

  function closeComposerOnEscape(event: KeyboardEvent<HTMLDivElement>) {
    // Portaled menus bubble through React too; they handle their own Escape.
    if (
      event.key === "Escape" &&
      !event.defaultPrevented &&
      event.currentTarget.contains(event.target as Node)
    ) {
      // Handled here, so an open session panel stays.
      event.preventDefault();
      setComposerOpen(false);
    }
  }

  const composer = composerOpen ? (
    <div className="pointer-events-none absolute inset-x-0 bottom-0 z-20 flex justify-center px-4 pb-6">
      <div
        data-testid="project-floating-composer"
        // drop-shadow() takes no spread, so this can't use the spread-based shadow tokens.
        className="project-floating-composer pointer-events-auto w-full max-w-3xl [filter:drop-shadow(0_16px_48px_rgb(var(--ui-shadow-neutral-rgb)/0.2))]"
        onKeyDown={closeComposerOnEscape}
      >
        <NewChatLandingScreen
          projectName={projectName}
          onSessionStarted={() => setComposerOpen(false)}
          onClose={() => setComposerOpen(false)}
        />
      </div>
    </div>
  ) : null;
  const overlayClearance = composerOpen ? "10rem" : undefined;
  const featureBoard = (
    <ProjectHomeContent orchestrator={orchestrator} projectName={projectName} linkRef={linkRef} />
  );
  // Without the project board, pending and failed lookups stay on main's gate, which shows
  // a spinner or an error.
  const factoryOn =
    !projectBoard && (factory.pending || factory.error !== null || factory.projectId !== null);
  if (!factoryOn) return featureBoard;

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      {/* Only the lanes and the panel scroll; the page stays put. */}
      <PageScroll
        className="overflow-hidden"
        maxWidthClassName="max-w-none"
        contentClassName="flex h-full"
        // A Factory board's controls sit right under the compact title row.
        extraTop={
          isMobile
            ? "0.75rem"
            : factory.projectId !== null
              ? "0.5rem"
              : "calc(3rem - var(--project-board-header-offset, 0px))"
        }
        extraBottom="0px"
      >
        <FactoryProjectGate
          projectName={projectName}
          searchQuery={searchQuery}
          sessionsBoard={featureBoard}
          composer={composer}
          overlayClearance={overlayClearance}
        />
      </PageScroll>
    </div>
  );
}

function ProjectHomeContent(props: {
  orchestrator: boolean;
  projectName: string;
  linkRef: string;
}) {
  const tickets = useProjectTicketsEnabled();
  return (
    <div className="relative flex min-h-0 min-w-0 flex-1 overflow-hidden">
      <div
        className="relative flex min-h-0 min-w-0 flex-1 flex-col"
        data-testid="project-main-section"
      >
        <ProjectHeaderHost />
        <ProjectHomeMain {...props} />
      </div>
      {tickets && <ProjectSidebar key={props.projectName} projectName={props.projectName} />}
    </div>
  );
}

function ProjectHomeMain({
  orchestrator,
  projectName,
  linkRef,
}: {
  orchestrator: boolean;
  projectName: string;
  /** The path segment naming this project in links: its ID, or a label-only project's name. */
  linkRef: string;
}) {
  const navigate = useNavigate();
  const isMobile = useIsMobileViewport();
  const tickets = useProjectTicketsEnabled();
  const composerOpen = useProjectComposerStore((state) => state.open) && !isMobile;
  const setComposerOpen = useProjectComposerStore((state) => state.setOpen);
  useEffect(() => () => setComposerOpen(false), [setComposerOpen]);
  // Kept per project, so coming back from a session shows the same matches.
  const [searchQuery, setSearchQuery] = useProjectBoardSearch(projectName);

  // Saved session-panel links redirect to the normal session on every viewport.
  const [searchParams] = useSearchParams();
  const panelSessionId = searchParams.get(PROJECT_PANEL_SESSION_PARAM);
  const panelTicketId = tickets ? searchParams.get("ticket") : null;
  const orchestratorOpen = tickets && orchestrator && panelTicketId === null;
  // A persona's session opened from the header shares the Lead's side chat.
  const personaSessionId =
    tickets && !orchestratorOpen && panelTicketId === null
      ? searchParams.get(PROJECT_PANEL_PERSONA_PARAM)
      : null;
  const hasPanel =
    panelSessionId !== null ||
    panelTicketId !== null ||
    orchestratorOpen ||
    personaSessionId !== null;
  const { state: locationState } = useLocation();
  // A ticket's short link opens it on its own page; any other ticket opens beside the board.
  const opensPage = opensTicketPage(locationState);
  const [ticketExpanded, setTicketExpanded] = useState(opensPage);
  // A phone shows an open ticket as its own page; a wider screen beside the board unless expanded.
  const ticketFillsPage = panelTicketId !== null && (ticketExpanded || isMobile);
  const hideBoard = (isMobile && hasPanel) || ticketFillsPage;
  useEffect(() => setTicketExpanded(opensPage), [projectName, panelTicketId, opensPage]);
  const replaceSearchParams = useReplaceSearchParams();
  const { projectId } = useTicketProject(projectName);
  // A Home page that's been removed, or isn't HTML, leaves the board as the front page.
  const homeSetting = useProjectHomeSetting(projectId);
  const homeFile = useProjectHomeFile(projectId, homeSetting.homePageId);
  const hasHome = homeFile.status === "loading" || homeFile.status === "ready";
  const persona = useProjectIdentities(personaSessionId ? projectId : null).data?.find(
    (identity) => identity.active_session_id === personaSessionId,
  );
  const personaName = persona?.name ?? "Team member";
  const isNewTicket = useNewTicketsOnOpen(projectId, panelTicketId);
  useMarkProjectTicketsSeen(projectId, tickets && !hideBoard);
  const closePanel = useCallback(() => {
    setTicketExpanded(false);
    // A ticket opened from another page, such as the Inbox, closes back to that page.
    if (searchParams.has("ticket") && returnsOnTicketClose(locationState)) {
      navigate(-1);
      return;
    }
    const next = closedPanelSearch(searchParams, { hasHome });
    if (orchestrator) {
      navigate(`${projectHomePath(linkRef)}${next.size ? `?${next}` : ""}`, { replace: true });
    } else replaceSearchParams(next);
  }, [searchParams, locationState, hasHome, replaceSearchParams, orchestrator, navigate, linkRef]);
  const { panelWidth, handleProps } = useResizablePanel(
    hasPanel,
    SESSION_PANEL_DEFAULT_WIDTH_VW,
    SESSION_PANEL_MIN_WIDTH_PX,
    "projectSessionPanelWidthPx",
  );
  useEffect(() => {
    if (!hasPanel) return;
    function closeOnEscape(event: globalThis.KeyboardEvent) {
      if (event.key === "Escape" && !event.defaultPrevented && !isKeyOwningOverlayOpen()) {
        event.preventDefault();
        if (ticketFillsPage && !isMobile) setTicketExpanded(false);
        else closePanel();
      }
    }
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [hasPanel, closePanel, ticketFillsPage, isMobile]);
  // On a phone the top bar's left round button takes the ticket page back to the board.
  usePhoneHeaderBack("Back to board", isMobile && panelTicketId !== null ? closePanel : null);

  function closeComposerOnEscape(event: KeyboardEvent<HTMLDivElement>) {
    // Portaled menus bubble through React too; they handle their own Escape.
    if (
      event.key === "Escape" &&
      !event.defaultPrevented &&
      event.currentTarget.contains(event.target as Node)
    ) {
      // Handled here, so an open session panel stays.
      event.preventDefault();
      setComposerOpen(false);
    }
  }

  const [boardMine, setBoardMine] = useBoardRequesterFilter(projectId ?? null);
  const [boardGrouping, setBoardGrouping] = useBoardGrouping(projectId ?? null);
  const leadSessionId = useProjectAgentSession(tickets ? (projectId ?? null) : null).sessionId;
  const now = useNow();
  // The counts follow the Yours toggle, since they read the lanes it filters.
  const boardProjectId = tickets ? (projectId ?? null) : null;
  const viewerId = useViewerId();
  const needsYouIds = useBoardCardIds(
    boardProjectId,
    boardMine,
    "needs-you",
    now.getTime(),
    viewerId,
  );
  const needsInputIds = useBoardCardIds(
    boardProjectId,
    boardMine,
    "needs-input",
    now.getTime(),
    viewerId,
  );
  const stalledIds = useBoardCardIds(boardProjectId, boardMine, "stalled", now.getTime(), viewerId);
  const cardFilter = boardCardFilter(searchParams);
  /** Show the Needs you, Needs input or Stalled view, or all tickets; Yours stays as it is. */
  const setBoardFilter = (filter: BoardCardFilter | null) => {
    const next = withBoardCardFilter(searchParams, filter);
    next.delete("tickets");
    replaceSearchParams(next);
  };
  // The Lead's and team members' side chats open beside whichever view is showing.
  const selectedView: ProjectHomeView = tickets
    ? projectHomeView(searchParams, { hasHome })
    : "board";
  // Files opens among the project's side tools, beside the board.
  const view = selectedView === "files" ? "board" : selectedView;
  const rulesBadge = usePendingMandateProposals(tickets ? (projectId ?? null) : null);
  // Main views drop the board selection while retaining an open project tool.
  const showTab = (nextView: ProjectHomeView) => {
    if (nextView === "files") {
      const next = new URLSearchParams(searchParams);
      next.set("panel", nextView);
      if (next.get(PROJECT_TAB_PARAM) === "files" || next.get(PROJECT_TAB_PARAM) === "rules")
        next.delete(PROJECT_TAB_PARAM);
      replaceSearchParams(next);
      return;
    }
    const next = nextView === "board" ? new URLSearchParams(searchParams) : new URLSearchParams();
    const tool = searchParams.get("panel");
    if (tool && tool !== "rules") next.set("panel", tool);
    else next.delete("panel");
    if (nextView === "summary") next.set(PROJECT_TAB_PARAM, PROJECT_SUMMARY_TAB);
    else if (nextView === "rules") next.set(PROJECT_TAB_PARAM, PROJECT_RULES_TAB);
    // A bare link opens the Home page, so the board names itself.
    else if (nextView === "board" && hasHome) next.set(PROJECT_TAB_PARAM, PROJECT_BOARD_TAB);
    else next.delete(PROJECT_TAB_PARAM);
    navigate(`${projectHomePath(linkRef)}${next.size ? `?${next}` : ""}`);
  };

  // Ticket boards reuse the session board's search store, so each project starts empty.
  const ticketSearch = useTicketSearchEnabled() && tickets;
  const settledSearch = useSettledTicketSearch(ticketSearch ? searchQuery : "");
  const searching = settledSearch !== "";
  // The member an ownership offer waits on sees it above every view but Rules, which holds it.
  const transferBanner =
    projectId && view !== "rules" ? (
      <ProjectTransferBanner projectId={projectId} onReview={() => showTab("rules")} />
    ) : null;
  // Phones keep these tools in the top bar.
  // Phones hold the project's actions in a labelled row of their own, above the tabs.
  const isPhone = useIsPhoneViewport();
  const phoneActions =
    tickets && isPhone ? (
      <ProjectBoardActions
        projectName={projectName}
        newSessionPath={projectNewSessionPath(projectName)}
        phoneRow
      />
    ) : null;

  // The Lead's chat, a team member's chat or a ticket, beside the view; a phone shows it alone.
  const sidePanel = hasPanel ? (
    <aside
      aria-label={
        orchestratorOpen
          ? "Lead side chat"
          : personaSessionId
            ? `${personaName} side chat`
            : "Ticket details"
      }
      // It closes on Escape, so page-wide Escape shortcuts leave keys inside it alone.
      data-escape-owner=""
      className={cn(
        "relative flex min-h-0 min-w-0 shrink-0 flex-col pt-1 pr-4 pb-4",
        ticketFillsPage && "pl-4",
      )}
      style={{ width: isMobile || ticketFillsPage ? "100%" : panelWidth }}
    >
      {!isMobile && !ticketFillsPage && (
        <div
          {...handleProps}
          aria-label="Resize session panel"
          className="group/resize absolute inset-y-0 -left-2 z-10 flex w-2 cursor-col-resize items-center justify-center outline-none"
        >
          <span className="h-9 w-0.5 rounded-full bg-muted-foreground/30 opacity-0 group-hover/resize:opacity-100 group-focus-visible/resize:opacity-100" />
        </div>
      )}
      {orchestratorOpen ? (
        <ProjectOrchestrator key={projectName} projectName={projectName} onClose={closePanel} />
      ) : personaSessionId ? (
        <ProjectPersonaChat
          key={personaSessionId}
          sessionId={personaSessionId}
          name={personaName}
          charter={teamMemberCharter(persona?.instructions)}
          onClose={closePanel}
        />
      ) : (
        panelTicketId !== null && (
          <ProjectTicketPanel
            key={`${projectName}:${panelTicketId}`}
            projectName={projectName}
            ticketId={panelTicketId}
            onClose={closePanel}
            onCreated={(id) =>
              replaceSearchParams(new URLSearchParams(ticketPanelSearch(id, searchParams)))
            }
            expanded={ticketFillsPage}
            onExpandedChange={isMobile ? undefined : setTicketExpanded}
            phonePage={isMobile}
          />
        )
      )}
    </aside>
  ) : null;

  if (panelSessionId) return <ProjectSessionPanel sessionId={panelSessionId} />;
  if (tickets && !orchestrator && !panelTicketId && isLegacyOrchestratorLink(searchParams))
    return (
      <PageScroll contentClassName="flex min-h-full" maxWidthClassName="max-w-none">
        <ProjectOrchestrator key={projectName} projectName={projectName} />
      </PageScroll>
    );

  if (view === "home" && projectId)
    return (
      <div className="relative flex min-h-0 flex-1 flex-col">
        <ProjectFileViewerHost projectId={projectId} />
        <PageScroll
          className={PAGE_FRAME_CLASS}
          data-testid="project-page-frame"
          maxWidthClassName="max-w-none"
          contentClassName="flex h-full flex-col"
          extraTop={isMobile ? "0.25rem" : "0.5rem"}
          extraBottom="0px"
        >
          {phoneActions}
          <ProjectHomePageView
            projectId={projectId}
            file={homeFile.file}
            canChoose={homeSetting.canChoose}
            onStopUsing={() => homeSetting.setHomePage(null)}
            renderToolbar={(controls) => (
              <>
                <ProjectHomeTabs
                  rulesBadge={rulesBadge}
                  view="home"
                  onChange={showTab}
                  showHome
                  end={controls}
                />
                {transferBanner}
              </>
            )}
            beside={sidePanel}
            pageHidden={hideBoard}
          />
        </PageScroll>
      </div>
    );

  if (view !== "board")
    return (
      <div className="relative flex min-h-0 flex-1 flex-col">
        <ProjectFileViewerHost projectId={projectId} />
        {/* The tabs bar stays put; only the view below its divider scrolls, as on the board. */}
        <PageScroll
          className={PAGE_FRAME_CLASS}
          data-testid="project-page-frame"
          maxWidthClassName="max-w-none"
          contentClassName="flex h-full flex-col"
          extraTop={isMobile ? "0.25rem" : "0.5rem"}
          extraBottom="0px"
          // The view pads its own bottom; a side chat needs the page's.
          insetBottom={hasPanel}
        >
          {phoneActions}
          <ProjectHomeTabs
            rulesBadge={rulesBadge}
            view={view}
            onChange={showTab}
            showHome={hasHome}
          />
          {transferBanner}
          <div className="flex min-h-0 flex-1">
            <div
              hidden={hideBoard}
              className={hideBoard ? "hidden" : "min-h-0 min-w-0 flex-1 overflow-y-auto"}
              style={{ paddingBottom: "calc(2rem + var(--omnigent-inset-bottom))" }}
              data-testid="project-view-scroll"
            >
              {view === "rules" ? (
                <ProjectRules key={projectName} projectName={projectName} />
              ) : (
                <ProjectSummary key={projectName} projectName={projectName} />
              )}
            </div>
            {sidePanel}
          </div>
        </PageScroll>
      </div>
    );

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      <ProjectFileViewerHost projectId={projectId} />
      {/* Only the lanes and the panel scroll; the page stays put. */}
      <PageScroll
        className={PAGE_FRAME_CLASS}
        data-testid="project-page-frame"
        maxWidthClassName="max-w-none"
        contentClassName="flex h-full flex-col"
        // Matches the compact project title row.
        extraTop={isMobile ? "0.25rem" : "0.5rem"}
        extraBottom="0px"
      >
        {!ticketFillsPage && phoneActions}
        {tickets && !ticketFillsPage && (
          <ProjectHomeTabs
            view="board"
            onChange={showTab}
            rulesBadge={rulesBadge}
            end={
              <>
                <ProjectEditStagesButton projectName={projectName} />
                {!searching && (
                  <BoardGroupMenu grouping={boardGrouping} onChange={setBoardGrouping} />
                )}
              </>
            }
            showHome={hasHome}
            trailing={
              <div className="flex items-center gap-2 max-sm:w-full max-sm:flex-col max-sm:items-stretch">
                {ticketSearch && (
                  <>
                    <Separator
                      orientation="vertical"
                      className="mx-1 h-5 bg-border-weak max-sm:hidden"
                    />
                    <TicketSearchBox value={searchQuery} onChange={setSearchQuery} />
                  </>
                )}
                {/* The chips don't narrow search results, so they hide while it shows. */}
                {!searching && (
                  <TicketBoardRequesterFilter
                    mine={boardMine}
                    onChange={setBoardMine}
                    needsYou={{
                      count: needsYouIds.length,
                      active: cardFilter === "needs-you",
                      onSelect: () => setBoardFilter("needs-you"),
                    }}
                    needsInput={{
                      count: needsInputIds.length,
                      active: cardFilter === "needs-input",
                      onSelect: () => setBoardFilter("needs-input"),
                    }}
                    stalled={{
                      count: stalledIds.length,
                      active: cardFilter === "stalled",
                      onSelect: () => setBoardFilter("stalled"),
                    }}
                    onShowAll={() => setBoardFilter(null)}
                    compact
                  />
                )}
              </div>
            }
          />
        )}
        {tickets && !ticketFillsPage && (
          <OutdatedHostBanner sessionId={leadSessionId} name="the Lead" className="mx-4 mb-2" />
        )}
        {tickets && !ticketFillsPage && transferBanner && (
          <div className="mx-4">{transferBanner}</div>
        )}
        <div className="flex min-h-0 flex-1">
          {tickets ? (
            <div
              hidden={hideBoard}
              className={hideBoard ? "hidden" : "flex min-h-0 min-w-0 flex-1"}
            >
              {searching && (
                <TicketSearchResults
                  projectId={projectId}
                  query={settledSearch}
                  selectedTicketId={panelTicketId}
                  onClear={() => setSearchQuery("")}
                />
              )}
              {/* Search keeps the board mounted, so clearing it restores the lanes at once. */}
              <div
                hidden={searching}
                className={searching ? "hidden" : "flex min-h-0 min-w-0 flex-1"}
              >
                <ProjectTicketBoard
                  projectName={projectName}
                  selectedTicketId={panelTicketId}
                  isNewTicket={isNewTicket}
                  ticketIds={ticketSelectionIds(searchParams)}
                  requesterFilterInHeader={!ticketFillsPage}
                  cardFilter={cardFilter}
                  overlayClearance={composerOpen ? "10rem" : undefined}
                />
              </div>
            </div>
          ) : (
            <ProjectKanbanBoard
              projectName={projectName}
              searchQuery={searchQuery}
              selectedSessionId={panelSessionId}
              onCloseQuickView={closePanel}
              overlayClearance={composerOpen ? "10rem" : undefined}
            />
          )}
          {sidePanel}
        </div>
      </PageScroll>
      {composerOpen && (
        <div
          className="pointer-events-none absolute inset-x-0 bottom-0 z-20 flex justify-center px-4 pb-6"
          // Centered over the board, clear of the session panel.
          style={{ right: hasPanel && !ticketFillsPage ? panelWidth : undefined }}
        >
          <div
            data-testid="project-floating-composer"
            // drop-shadow() takes no spread, so this can't use the spread-based shadow tokens.
            className="project-floating-composer pointer-events-auto w-full max-w-3xl [filter:drop-shadow(0_16px_48px_rgb(var(--ui-shadow-neutral-rgb)/0.2))]"
            onKeyDown={closeComposerOnEscape}
          >
            <NewChatLandingScreen
              projectName={projectName}
              onSessionStarted={() => setComposerOpen(false)}
            />
          </div>
        </div>
      )}
    </div>
  );
}
