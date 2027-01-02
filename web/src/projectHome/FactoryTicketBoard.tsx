// A Factory project's home: its tickets in the project's stage lanes, with a
// ticket's detail open in a side panel. Filing needs Editor; the server decides.

import { DocumentTitle, joinTitle, useDocumentTitle } from "@/lib/documentTitle";
import {
  memo,
  type ComponentProps,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
  type RefObject,
} from "react";
import {
  DndContext,
  DragOverlay,
  MouseSensor,
  TouchSensor,
  useDroppable,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import {
  type InfiniteData,
  type UseInfiniteQueryResult,
  skipToken,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  ChevronsLeftIcon,
  ChevronsLeftRightIcon,
  ChevronsRightIcon,
  ChevronsRightLeftIcon,
  CircleAlertIcon,
  HouseIcon,
  ListIcon,
  PanelsTopLeftIcon,
  ScrollTextIcon,
} from "lucide-react";
import { toast } from "sonner";
import { type AutoLoadBudget, useLoadMoreWhenVisible } from "@/components/InfiniteScrollSentinel";
import { Button } from "@/components/ui/button";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Spinner } from "@/components/ui/spinner";
import {
  Tabs,
  TabsList,
  TabsTrigger,
  tabsListVariants,
  tabsTriggerClassName,
} from "@/components/ui/tabs";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { useProjectConfigRecord } from "@/hooks/useConversations";
import { isFilteredProjectConfig } from "@/lib/projectsApi";
import { useViewerId } from "@/hooks/useViewerId";
import { useElementWidth } from "@/hooks/useElementWidth";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useInertRef } from "@/hooks/useInertRef";
import { useResizablePanel } from "@/hooks/useResizablePanel";
import { isKeyOwningOverlayOpen, isTextEntry } from "@/lib/hotkeys";
import {
  Link,
  useLocation,
  isNewNavigation,
  useNavigate,
  useNavigationType,
  useIsInitialNavigation,
  useReplaceSearchParams,
  useSearchParams,
} from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  LEAD_IDENTITY_ID,
  canEditBoard,
  canManageShares,
  factoryKeys,
  formatTicketCount,
  sumTicketCounts,
  getReadState,
  getTicketSummary,
  getTicketCounts,
  listTickets,
  setHomeSpace,
  ticketGroupings,
  updateTicket,
  writeErrorMessage,
  type TicketActions,
  type TicketSearchResult,
  type FactoryStage,
  type FactoryWorkRules,
  type StageCount,
  type Ticket,
  type TicketGroup,
  type TicketReadState,
  type TicketReadPages,
  type TicketSeenAcknowledgements,
} from "@/lib/factoryApi";
import { isSupersededWrite } from "@/lib/supersededWrite";
import {
  registerRateLimitRecovery,
  rateLimitRefusalCount,
  rateLimitRemainingMs,
} from "@/lib/throttleWindow";
import { createStoredPreference } from "@/lib/storedChoicePreference";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { ApiError } from "@/lib/sessionsApi";
import { endStages, finishedSummary, stageOutcome } from "@/lib/factoryStages";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { useScrollRestore } from "@/shell/useScrollRestore";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { TicketFilterMenu } from "./FactoryTicketFilterMenu";
import {
  hasTicketFilterParams,
  hasTicketFilters,
  readSavedTicketFilters,
  ticketFilterStorageKey,
  ticketFiltersFromSearch,
  isExplicitNow,
  ticketFilterSearch,
  ticketFilterRestrictions,
  withTicketFilters,
  writeSavedTicketFilters,
  type TicketFilters,
} from "./factoryTicketFilters";
import { FactoryShareDialog } from "./FactoryShareDialog";
import { FactoryProjectSpend } from "./FactoryProjectSpend";
import { ProjectSettingsDialog } from "@/shell/ProjectSettingsDialog";
import { FactoryStagesDialog } from "./FactoryStagesDialog";
import { FactoryMandateDialog } from "./FactoryMandateDialog";
import { usePendingMandateProposalsState } from "./usePendingMandateProposals";
import { FactoryHomeSpaceNotice, suggestableHomeSpace } from "./FactoryHomeSpaceNotice";
import { FactoryHomeSpaceDialog } from "./FactoryHomeSpaceDialog";
import { FactoryRemoveHomeSpaceDialog } from "./FactoryRemoveHomeSpaceDialog";
import { FactoryProjectHomeSpace } from "./FactoryProjectHomeSpace";
import { FactoryProjectRules, agentTeamsSearch } from "./FactoryProjectRules";
import { FactoryProjectMemory } from "./FactoryProjectMemory";
import { isSpaceUnavailable, useSpace, useSpacesEnabled } from "@/spaces/ui/spaceQueries";
import { FactoryNewTicketTrigger, focusNewTicketTrigger } from "./FactoryProjectActions";
import { StageBadge, StageIcon } from "./FactoryStageAppearance";
import {
  FactorySetupProject,
  FactorySetupProjectSender,
  FactorySetupUnderway,
  LEAD_STARTING_STATUS,
  useLeadTranscriptEmpty,
  useSetupCommandPending,
  useSetupKnownComplete,
  useSetupPrompt,
} from "./FactorySetupProject";
import { FactoryTeamDialog, teamAccess } from "./FactoryTeamDialog";
import { FactoryTeamPanel, useTeamAttention } from "./FactoryTeamPanel";
import { FactoryProjectAutomations, useUnavailableProjectTools } from "./FactoryProjectAutomations";
import {
  FACTORY_PROJECT_TOOL_MIN_WIDTH_PX,
  FactoryProjectToolsRail,
  availableProjectTool,
  isDialogProjectTool,
  type FactoryProjectToolId,
} from "./FactoryProjectToolsRail";
import {
  REVIEWER_SETUP_ATTENTION,
  resolveReviewStageName,
  useReviewerSetupNeeded,
} from "./FactoryReviewerStatus";
import { FactoryTicketGroups, TicketGroupMenu } from "./FactoryTicketGroups";
import { useRefreshSettingsOnRefusal, useReportRefusal } from "./useFactoryRefusal";
import { TicketCard, TicketCardRelationsProvider, TicketCards } from "./FactoryTicketCards";
import { FactoryNewTicketPanel } from "./FactoryNewTicketPanel";
import { useFactoryUpdatesProject } from "./useTicketActivityPush";
import { FactoryTicketPanel } from "./FactoryTicketPanel";
import { FactoryTicketSearchResults } from "./FactoryTicketSearchResults";
import { LaneTabs } from "./LaneTabs";
import { ProjectFilesView } from "./ProjectFilesView";
import {
  ProjectBoardSearch,
  useProjectTicketSearchNavigation,
  useProjectComposerStore,
} from "./ProjectHomeHeader";
import { ProjectSessionPanel } from "./ProjectSessionPanel";
import { collapsedLanes, useLanePreferences, usePhoneLane } from "./factoryBoardLanes";
import { LANE_DIVIDER_CLASS } from "./factoryBoardStyles";
import {
  FACTORY_NEW_TICKET,
  PROJECT_PANEL_CHAT_PARAM,
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_PANEL_TICKET_PARAM,
  PROJECT_OPEN_LEAD_PARAM,
  PROJECT_ACTIONS_TRIGGER_ATTRIBUTE,
  PROJECT_LEAD_TRIGGER_ATTRIBUTE,
  PROJECT_TOOL_PARAM,
  liveRoleForSession,
  projectBoardSessionPanelSearch,
  projectToolSearch,
  restoredView,
  withLegacyFilesTool,
  withRestoredView,
} from "./projectHomeNavigation";
import {
  AmbiguousFactoryProjectError,
  readFactorySettings,
  useFactoryProject,
} from "./useFactoryProject";
import { useFinishedFold } from "./useFinishedFold";
import { useFactoryLead } from "./useFactoryLead";
import { isProjectSessionPanelOpen, useProjectLeadRequest } from "./ProjectLeadButton";
import { usePreviousPanelSession } from "./usePreviousPanelSession";

const SEARCH_DEBOUNCE_MS = 250;

/** A project page's view as its URL's tab names it; the Board has no tab. */
type ProjectView = "home" | "rules" | "";

const PROJECT_VIEWS: readonly ProjectView[] = ["", "home", "rules"];

// A close before identity resolves must survive leaving the project.
const pendingPanelClears = new Map<string, { ticket?: boolean; sessions?: ProjectView[] }>();

/** The view a project URL's tab names; the Board has no tab. */
function projectViewTab(tab: string | null): ProjectView {
  return tab === "home" || tab === "rules" ? tab : "";
}

/** The view and panels *viewerId* last left *projectId* on; each view keeps its own side chat. */
function factoryBoardMemory(viewerId: string, projectId: string) {
  const key = (name: string) => `omnigent.factoryBoard.${name}.${viewerId}.${projectId}`;
  const sessionPreference = (name: string) =>
    createStoredPreference(key(name), (stored) => stored, "");
  return {
    sessionPreferences: {
      "": sessionPreference("sessionPanel"),
      home: sessionPreference("homeSessionPanel"),
      rules: sessionPreference("rulesSessionPanel"),
    } satisfies Record<ProjectView, unknown>,
    ticketPreference: createStoredPreference(key("ticketPanel"), (stored) => stored, ""),
    viewPreference: createStoredPreference(key("view"), projectViewTab, ""),
  };
}

/** Notes that the viewer closed *view*'s side chat before their identity resolved. */
function addPendingSessionClear(projectId: string, view: ProjectView) {
  const pending = pendingPanelClears.get(projectId);
  const sessions = pending?.sessions ?? [];
  if (!sessions.includes(view))
    pendingPanelClears.set(projectId, { ...pending, sessions: [...sessions, view] });
}

/** Parameters with which a project link names its own panel, so no remembered one returns. */
const PROJECT_PANEL_PARAMS = [
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_PANEL_TICKET_PARAM,
  PROJECT_OPEN_LEAD_PARAM,
  PROJECT_TOOL_PARAM,
  "view",
];

/** Adds the ticket and chat saved in *stored* to *search*, returning the ticket, if any. */
function addRememberedTicket(search: URLSearchParams, stored: string): string | null {
  const remembered = new URLSearchParams(stored);
  const ticketId = remembered.get(PROJECT_PANEL_TICKET_PARAM);
  if (!ticketId || ticketId === FACTORY_NEW_TICKET) return null;
  search.set(PROJECT_PANEL_TICKET_PARAM, ticketId);
  const chat = remembered.get(PROJECT_PANEL_CHAT_PARAM);
  if (chat !== null) search.set(PROJECT_PANEL_CHAT_PARAM, chat);
  return ticketId;
}

/** *search* on the Home or Config view the viewer left the project on, with its ticket. */
function rememberedViewSearch(
  search: URLSearchParams,
  viewerId: string,
  projectId: string,
): { search: URLSearchParams; ticketId: string | null } | null {
  const { ticketPreference, viewPreference } = factoryBoardMemory(viewerId, projectId);
  const view = viewPreference.read();
  if (!view) return null;
  const next = new URLSearchParams(search);
  next.set("tab", view);
  const ticketId = pendingPanelClears.get(projectId)?.ticket
    ? null
    : addRememberedTicket(next, ticketPreference.read());
  return { search: next, ticketId };
}

/** One loaded page of a lane: its tickets and which of them the caller hasn't read. */
export interface LanePage {
  tickets: Ticket[];
  readState: TicketReadState[];
  unread: string[];
  next_cursor: string | null;
}
function FactoryBoardPlaceholder({
  children,
  composer,
}: {
  children: ReactNode;
  composer?: ReactNode;
}) {
  return (
    <div className="relative flex min-h-0 min-w-0 flex-1">
      {children}
      {composer}
    </div>
  );
}
/** A project page's views, as its tabs and the browser tab title name them. */
const PROJECT_VIEW_LABELS = { home: "Home", board: "Board", rules: "Config" } as const;

/** The ticket board for a Factory project; any other project keeps its sessions board. */
export function FactoryProjectGate({
  projectName,
  searchQuery,
  sessionsBoard,
  composer,
  overlayClearance,
}: {
  projectName: string;
  searchQuery: string;
  sessionsBoard: ReactNode;
  composer?: ReactNode;
  overlayClearance?: string;
}) {
  const { projectId, owner, creatorControls, pending, error, retry } =
    useFactoryProject(projectName);
  useFactoryUpdatesProject(projectId);
  const [searchParams] = useSearchParams();
  const location = useLocation();
  const navigationType = useNavigationType();
  const initialNavigation = useIsInitialNavigation();
  const replaceSearchParams = useReplaceSearchParams();
  const viewerId = useSyncExternalStore(subscribeIdentity, getCurrentUserId);
  // An arrival on the bare project URL takes in the Home or Config view the viewer left, and
  // its ticket, before the board mounts, so the Board never shows first. Back keeps its URL.
  const [arrivedProject, setArrivedProject] = useState<string | null>(null);
  const arriving =
    projectId !== null &&
    arrivedProject !== projectId &&
    (navigationType === "PUSH" || initialNavigation) &&
    !composer &&
    !searchParams.has("tab") &&
    !hasTicketFilterParams(searchParams) &&
    !PROJECT_PANEL_PARAMS.some((name) => searchParams.has(name));
  const returnTo =
    projectId !== null && arriving && viewerId !== null
      ? rememberedViewSearch(searchParams, viewerId, projectId)
      : null;
  // An arrival before the viewer is known, as after a failed /v1/me, restores once they are.
  const waitingForViewer = arriving && viewerId === null;
  if (projectId !== null && arrivedProject !== projectId && returnTo === null && !waitingForViewer)
    setArrivedProject(projectId);
  // A project without Factory ends the visit, so a link back is a new arrival.
  if (!pending && projectId === null && arrivedProject !== null) setArrivedProject(null);
  const returnSearch = returnTo?.search.toString() ?? null;
  const returnTicket = returnTo?.ticketId ?? null;
  useLayoutEffect(() => {
    if (returnSearch === null) return;
    replaceSearchParams(returnSearch, withRestoredView(location.state, returnTicket));
  }, [returnSearch, returnTicket, replaceSearchParams, location.state]);
  // Until the project's settings load, name the view the link asks for.
  const placeholderView =
    projectViewTab(returnTo?.search.get("tab") ?? searchParams.get("tab")) || "board";
  const placeholderTitle = (
    <DocumentTitle title={joinTitle(projectName, PROJECT_VIEW_LABELS[placeholderView])} />
  );
  if (pending || returnTo !== null) {
    return (
      <FactoryBoardPlaceholder composer={composer}>
        {placeholderTitle}
        <div className="flex flex-1 justify-center py-10">
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading project" />
        </div>
      </FactoryBoardPlaceholder>
    );
  }
  if (error) {
    return (
      <FactoryBoardPlaceholder composer={composer}>
        {placeholderTitle}
        <div role="alert" className="flex flex-1 flex-col items-center gap-3 p-6">
          <p>
            {error instanceof AmbiguousFactoryProjectError
              ? error.message
              : "Couldn’t load this project’s board."}
          </p>
          <Button variant="outline" size="sm" onClick={retry}>
            Try again
          </Button>
        </div>
      </FactoryBoardPlaceholder>
    );
  }
  if (projectId === null) return sessionsBoard;
  return (
    <FactoryProjectHome
      key={projectId}
      owner={owner}
      creatorControls={creatorControls}
      projectId={projectId}
      projectName={projectName}
      searchQuery={searchQuery}
      composer={composer}
      overlayClearance={overlayClearance}
    />
  );
}

function FactoryProjectHome(props: ComponentProps<typeof FactoryProjectHomeContent>) {
  const searchQuery = useDebouncedValue(props.searchQuery.trim(), SEARCH_DEBOUNCE_MS);
  return <FactoryProjectHomeContent {...props} searchQuery={searchQuery} />;
}

const FactoryProjectHomeContent = memo(function FactoryProjectHomeContent({
  owner,
  creatorControls,
  projectId,
  projectName,
  searchQuery,
  composer,
  overlayClearance,
}: {
  owner: boolean;
  creatorControls: boolean;
  projectId: string;
  projectName: string;
  searchQuery: string;
  composer?: ReactNode;
  overlayClearance?: string;
}) {
  const viewerId = useViewerId();
  const spacesEnabled = useSpacesEnabled();
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => readFactorySettings(projectId),
    retry: false,
    staleTime: 30_000,
  });
  const projectRecord = useProjectConfigRecord(!owner && creatorControls ? projectId : null);
  // Keep inline controls on servers that don't return shared config to Managers yet.
  // A failed refetch keeps the loaded record, so an open settings dialog stays open.
  const projectSettingsEditable =
    owner ||
    (creatorControls &&
      projectRecord.data !== undefined &&
      !isFilteredProjectConfig(projectRecord.data));
  // Settings say which owners this viewer may filter by, so they only count for the
  // viewer they arrived for; a switched viewer refetches before anything is pruned.
  const [eligibilityViewerId, setEligibilityViewerId] = useState(viewerId);
  const settingsUpdatedAt = settings.dataUpdatedAt;
  const refetchSettings = settings.refetch;
  useEffect(() => {
    if (settingsUpdatedAt) setEligibilityViewerId(viewerId);
    // Only a new settings response re-tags the viewer.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settingsUpdatedAt]);
  useEffect(() => {
    if (eligibilityViewerId !== viewerId) void refetchSettings();
  }, [eligibilityViewerId, viewerId, refetchSettings]);
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const location = useLocation();
  const navigationType = useNavigationType();
  const initialNavigation = useIsInitialNavigation();
  const replaceSearchParams = useReplaceSearchParams();
  // @deprecated Old Summary links open the Board without their Summary-only parameters.
  // Remove this redirect in 0.29.0.
  useEffect(() => {
    if (searchParams.get("tab") !== "summary") return;
    const next = new URLSearchParams(searchParams);
    next.delete("tab");
    next.delete("section");
    replaceSearchParams(next);
  }, [searchParams, replaceSearchParams]);
  const tab = searchParams.get("tab");
  const ticketId = searchParams.get(PROJECT_PANEL_TICKET_PARAM);
  const requestedSessionId = searchParams.get(PROJECT_PANEL_SESSION_PARAM);
  // The rail’s Lead toggle loads the roster on a fresh board, even with Team closed.
  const identities = useFactoryLead(projectId, requestedSessionId !== null);
  const teamNeedsResponse = useTeamAttention(
    projectId,
    settings.data?.enabled ? identities.data?.data : undefined,
  );
  useProjectLeadRequest(projectId);
  const sessionPanelIdentity =
    identities.data?.data.find(
      (identity) =>
        !identity.retired &&
        identity.active_session_id === requestedSessionId &&
        requestedSessionId !== null &&
        isProjectSessionPanelOpen(searchParams, requestedSessionId),
    ) ?? null;
  const sessionPanelId = sessionPanelIdentity?.active_session_id ?? null;
  // The team chat the panel moved here from, while the roster still has it.
  const previousPanelSessionId = usePreviousPanelSession(sessionPanelId);
  const previousPanelIdentity = liveRoleForSession(identities.data?.data, previousPanelSessionId);
  const boardRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLElement>(null);
  const sessionPanelRef = useRef<HTMLElement>(null);
  const toolTabs = useRef<HTMLDivElement>(null);
  const previousTicket = useRef(ticketId);
  const previousSessionPanel = useRef<string | null>(null);
  const previousSessionWasLead = useRef(true);
  const teamOpenedSession = useRef<string | null>(null);
  // Config's Back to a chat moves focus into the chat panel it reopens.
  const chatReturnTakesFocus = useRef(false);
  // Phone role links open the session; a chat already open stays mounted on resize.
  const phone = useIsMobileViewport();
  const chatSessionId =
    ticketId !== null && ticketId !== FACTORY_NEW_TICKET
      ? searchParams.get(PROJECT_PANEL_CHAT_PARAM)
      : null;
  const [expansion, setExpansion] = useState({ ticketId, expanded: false });
  // Each newly selected ticket starts restored, including browser-history navigation.
  if (expansion.ticketId !== ticketId) setExpansion({ ticketId, expanded: false });
  const expanded = expansion.ticketId === ticketId && expansion.expanded;
  const splitRef = useRef<HTMLDivElement>(null);
  const boardAndTicketRef = useRef<HTMLDivElement>(null);
  const composerOpen = Boolean(composer);
  const memory = useMemo(
    () => (viewerId === null ? null : factoryBoardMemory(viewerId, projectId)),
    [viewerId, projectId],
  );
  const ticketPreference = memory?.ticketPreference ?? null;
  const homeSpaceId =
    owner && spacesEnabled && settings.data?.beta_available === true
      ? (settings.data.home_space_id ?? null)
      : null;
  // A Home or Config no longer offered shows the Board, so it counts as the Board.
  const unavailableView =
    (tab === "home" && homeSpaceId === null) ||
    (tab === "rules" && settings.data?.beta_available !== true);
  const panelView = unavailableView ? "" : projectViewTab(tab);
  const ticketPanelSearch = new URLSearchParams();
  if (ticketId !== null && ticketId !== FACTORY_NEW_TICKET) {
    ticketPanelSearch.set(PROJECT_PANEL_TICKET_PARAM, ticketId);
    if (chatSessionId !== null) ticketPanelSearch.set(PROJECT_PANEL_CHAT_PARAM, chatSessionId);
  }
  const ticketPanelChoice = ticketPanelSearch.toString();
  const panelRestore = useRef({
    memory,
    handled: false,
    restoredTicket: null as string | null,
    unavailableTicket: null as string | null,
  });
  const panelLocation = useRef({
    memory,
    location,
    panelView,
    ticketId,
    requestedSessionId,
    // Restore on an initial arrival or an in-app link, including one the gate took to its view.
    canRestore:
      navigationType === "PUSH" ||
      initialNavigation ||
      (navigationType === "REPLACE" && restoredView(location.state) !== null),
  });
  useLayoutEffect(() => {
    const previous = panelLocation.current;
    const sameScope = previous.memory === memory;
    const newArrival = isNewNavigation(previous.location, location, navigationType);
    panelLocation.current = {
      memory,
      location,
      panelView,
      ticketId,
      requestedSessionId,
      canRestore: newArrival ? navigationType === "PUSH" : previous.canRestore,
    };
    if (!sameScope) return;
    if (newArrival) panelRestore.current.handled = false;
    // Switching views hides panels without forgetting them, and the new view brings back its own.
    if (previous.panelView !== panelView) {
      panelRestore.current.handled = false;
      return;
    }
    // A removed parameter on the same view closes that panel.
    if (previous.ticketId !== null && ticketId === null) {
      if (memory === null)
        pendingPanelClears.set(projectId, { ...pendingPanelClears.get(projectId), ticket: true });
      else memory.ticketPreference.write("");
      panelRestore.current.restoredTicket = null;
      panelRestore.current.handled = true;
    }
    if (previous.requestedSessionId !== null && requestedSessionId === null) {
      if (memory === null) addPendingSessionClear(projectId, panelView);
      else memory.sessionPreferences[panelView].write("");
      panelRestore.current.handled = true;
    }
  }, [memory, projectId, location, navigationType, ticketId, requestedSessionId, panelView]);
  const restorePanels = useCallback(() => {
    if (panelRestore.current.memory !== memory) {
      panelRestore.current = {
        memory,
        handled: false,
        restoredTicket: null,
        unavailableTicket: null,
      };
    }
    if (memory === null) return;
    const { sessionPreferences, viewPreference } = memory;
    const sessionPreference = sessionPreferences[panelView];
    // A close before identity resolved still forgets the viewer's saved panel.
    const pendingClear = pendingPanelClears.get(projectId);
    if (pendingClear) {
      if (pendingClear.ticket) memory.ticketPreference.write("");
      for (const view of pendingClear.sessions ?? []) sessionPreferences[view].write("");
      pendingPanelClears.delete(projectId);
      panelRestore.current.handled = true;
    }
    if (viewPreference.read() !== panelView) viewPreference.write(panelView);
    if (sessionPanelId !== null) {
      panelRestore.current.handled = true;
      panelRestore.current.restoredTicket = null;
      if (memory.ticketPreference.read()) memory.ticketPreference.write("");
      if (sessionPreference.read() !== sessionPanelId) sessionPreference.write(sessionPanelId);
      return;
    }
    if (ticketId !== null) {
      panelRestore.current.handled = true;
      if (ticketId === FACTORY_NEW_TICKET) return;
      if (panelRestore.current.restoredTicket !== ticketId)
        panelRestore.current.restoredTicket = null;
      if (panelRestore.current.unavailableTicket !== ticketId) {
        panelRestore.current.unavailableTicket = null;
        if (memory.ticketPreference.read() !== ticketPanelChoice)
          memory.ticketPreference.write(ticketPanelChoice);
      }
      // The ticket shows beside every view, so it takes the place of each view's chat.
      for (const view of PROJECT_VIEWS)
        if (sessionPreferences[view].read()) sessionPreferences[view].write("");
      return;
    }
    if (PROJECT_PANEL_PARAMS.some((name) => searchParams.has(name)) || composerOpen) {
      panelRestore.current.handled = true;
      return;
    }
    if (panelRestore.current.handled) return;
    if (!panelLocation.current.canRestore) {
      panelRestore.current.handled = true;
      return;
    }
    const next = new URLSearchParams(searchParams);
    // Home and Config take their ticket from the arrival that opened them.
    if (panelView === "") {
      const rememberedTicketId = addRememberedTicket(next, memory.ticketPreference.read());
      if (rememberedTicketId !== null) {
        panelRestore.current.handled = true;
        panelRestore.current.restoredTicket = rememberedTicketId;
        replaceSearchParams(next);
        return;
      }
    }
    const remembered = sessionPreference.read();
    if (remembered && (!identities.isSuccess || identities.isFetching)) return;
    panelRestore.current.handled = true;
    if (!remembered) return;
    if (liveRoleForSession(identities.data?.data, remembered) === null) {
      sessionPreference.write("");
      return;
    }
    // A view no longer offered opens the Board's chat on the Board.
    if (unavailableView) next.delete("tab");
    replaceSearchParams(new URLSearchParams(projectBoardSessionPanelSearch(next, remembered)));
  }, [
    memory,
    panelView,
    unavailableView,
    projectId,
    ticketId,
    ticketPanelChoice,
    searchParams,
    sessionPanelId,
    composerOpen,
    identities.isSuccess,
    identities.isFetching,
    identities.data,
    replaceSearchParams,
  ]);
  // Files hides behind an open ticket or the composer. Its tool stays in the URL, so it
  // returns once they close.
  // An old view=files link names the Files tool until the rewrite below replaces it.
  const unavailableAutomationTools = useUnavailableProjectTools();
  const unavailableTools = useMemo(() => {
    const unavailable = new Set(unavailableAutomationTools);
    if (settings.data?.beta_available !== true) unavailable.add("memory");
    return unavailable;
  }, [unavailableAutomationTools, settings.data?.beta_available]);
  const [memorySelection, setMemorySelection] = useState<{
    projectId: string;
    path: string;
  } | null>(null);
  const requestedTool = availableProjectTool(
    searchParams.get(PROJECT_TOOL_PARAM) ?? (searchParams.get("view") === "files" ? "files" : null),
    unavailableTools,
  );
  const selectedTool =
    sessionPanelId !== null || (requestedTool === "files" && (ticketId !== null || composerOpen))
      ? null
      : requestedTool;
  // The tool the page loads with leaves focus alone; one opened afterwards takes it.
  const [loadedTool, setLoadedTool] = useState(selectedTool);
  if (loadedTool !== null && selectedTool !== loadedTool) setLoadedTool(null);
  // A dialog tool opens over the board, so only a panel tool changes the layout below.
  const panelTool = isDialogProjectTool(selectedTool) ? null : selectedTool;
  // Too narrow for the board, ticket and tool side by side, the tool takes the ticket's place,
  // as it covers it on a phone. The ticket stays mounted but out of reach until the tool closes.
  const rowWidth = useElementWidth(splitRef);
  const narrowRow =
    rowWidth > 0 &&
    rowWidth < BOARD_MIN_WIDTH_PX + TICKET_MIN_WIDTH_PX + FACTORY_PROJECT_TOOL_MIN_WIDTH_PX;
  // An expanded ticket already stands in the board's place, so it fits beside the tool.
  const toolWouldCover =
    ticketId !== null && panelTool !== null && (phone || (narrowRow && !expanded));
  // The tool covers only the ticket already open; one opened over it is the latest choice,
  // so it shows and the tool closes.
  const [ticketBeforeTool, setTicketBeforeTool] = useState(ticketId);
  if (!toolWouldCover && ticketBeforeTool !== ticketId) setTicketBeforeTool(ticketId);
  const ticketOpenedOverTool = toolWouldCover && ticketId !== ticketBeforeTool;
  const toolCoversTicket = toolWouldCover && !ticketOpenedOverTool;
  // Before the row is measured the tool may yet cover the ticket, so its activity waits.
  const toolMayCoverTicket =
    toolCoversTicket || (ticketId !== null && panelTool !== null && !expanded && rowWidth === 0);
  const ticketPanelRef = useInertRef<HTMLElement>(toolCoversTicket, panelRef);
  const resize = useResizablePanel(
    ticketId !== null && !expanded && !phone,
    40,
    TICKET_MIN_WIDTH_PX,
    "factoryTicketPanelWidthPx",
    {
      containerRef: boardAndTicketRef,
      minSiblingWidthPx: BOARD_MIN_WIDTH_PX,
      maxWidthPx: 960,
      defaultWidthPx: 448,
      label: "Resize ticket panel",
    },
  );
  const sessionResize = useResizablePanel(
    sessionPanelId !== null && !phone,
    40,
    TICKET_MIN_WIDTH_PX,
    "projectSessionPanelWidthPx",
    {
      containerRef: boardAndTicketRef,
      minSiblingWidthPx: BOARD_MIN_WIDTH_PX,
      maxWidthPx: 960,
      defaultWidthPx: 448,
      label: "Resize session panel",
    },
  );
  const queryClient = useQueryClient();
  const homeOpen = homeSpaceId !== null && searchParams.get("tab") === "home" && !composerOpen;
  const rulesOpen =
    settings.data?.beta_available === true && searchParams.get("tab") === "rules" && !composerOpen;
  const selectedView = homeOpen ? "home" : rulesOpen ? "rules" : "board";
  useDocumentTitle(joinTitle(projectName, PROJECT_VIEW_LABELS[selectedView]));
  // Older Factory servers have no Rules view, so their Team editor keeps its modal shell.
  const [teamDialogMember, setTeamDialogMember] = useState<string | null>(null);
  const [homeSpaceDialogOpen, setHomeSpaceDialogOpen] = useState(false);
  const [removeHomeSpaceFor, setRemoveHomeSpaceFor] = useState<string | null>(null);
  if (
    homeSpaceDialogOpen &&
    (!owner || !spacesEnabled || settings.data?.beta_available === false)
  ) {
    setHomeSpaceDialogOpen(false);
  }
  const activeHomeProject = useRef<string | null>(projectId);
  useEffect(() => {
    activeHomeProject.current = projectId;
    return () => {
      activeHomeProject.current = null;
    };
  }, [projectId]);
  const unlinkHomeSpace = useMutation({
    mutationFn: (expectedHomeSpaceId: string) => setHomeSpace(projectId, null, expectedHomeSpaceId),
    onSuccess: (updated) => {
      setRemoveHomeSpaceFor(null);
      queryClient.setQueryData(factoryKeys.settings(projectId), updated);
      void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
      if (activeHomeProject.current !== projectId) return;
      if (searchParams.get("tab") === "home") {
        const next = new URLSearchParams(searchParams);
        next.delete("tab");
        replaceSearchParams(next);
      }
    },
    onError: (error) => {
      toast.error(`Couldn’t remove Home space: ${writeErrorMessage(error)}`);
      if (error instanceof ApiError && error.status === 409) {
        void queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) });
      }
    },
  });
  if (
    removeHomeSpaceFor !== null &&
    removeHomeSpaceFor !== homeSpaceId &&
    !unlinkHomeSpace.isPending
  ) {
    setRemoveHomeSpaceFor(null);
  }
  const [rulesDialog, setRulesDialog] = useState<
    "stages" | "settings" | "mandate" | "share" | null
  >(null);
  if (
    rulesDialog !== null &&
    ((settings.data?.beta_available === false && rulesDialog !== "mandate") ||
      (rulesDialog === "settings" && !projectSettingsEditable) ||
      (rulesDialog === "mandate" &&
        settings.data !== undefined &&
        !teamAccess(owner, settings.data.permission_level).canManage) ||
      (rulesDialog === "stages" &&
        settings.data !== undefined &&
        !canEditBoard(settings.data.permission_level)) ||
      (rulesDialog === "share" &&
        settings.data !== undefined &&
        !canManageShares(settings.data.permission_level)))
  )
    setRulesDialog(null);
  const mainAreaVisible =
    !expanded && !(phone && (ticketId !== null || panelTool !== null || sessionPanelId !== null));
  const boardHidden = !mainAreaVisible || homeOpen || rulesOpen;
  const sessionPanelReturnTarget = useCallback(
    (sessionId: string, isLead: boolean) => {
      const teamTab = toolTabs.current?.querySelector<HTMLElement>(
        '[role="tab"][aria-label^="Team"]',
      );
      const projectActions = document.querySelector<HTMLElement>(
        `[${PROJECT_ACTIONS_TRIGGER_ATTRIBUTE}]`,
      );
      const lead = document.querySelector<HTMLElement>(`[${PROJECT_LEAD_TRIGGER_ATTRIBUTE}]`);
      const returnsToTeam = teamOpenedSession.current === sessionId || !isLead;
      if (returnsToTeam)
        return phone ? (projectActions ?? lead) : (teamTab ?? projectActions ?? lead);
      return lead ?? projectActions ?? teamTab;
    },
    [phone],
  );
  useLayoutEffect(() => {
    const active = document.activeElement;
    const sessionPanelTakesFocus =
      sessionPanelId !== null &&
      previousSessionPanel.current === null &&
      (phone || teamOpenedSession.current === sessionPanelId || chatReturnTakesFocus.current);
    if (sessionPanelTakesFocus) sessionPanelRef.current?.focus();
    const previousSessionId = previousSessionPanel.current;
    if (previousSessionId !== null && previousSessionId !== sessionPanelId) {
      const returnTo = sessionPanelReturnTarget(previousSessionId, previousSessionWasLead.current);
      // Team origin belongs only to the session that Team opened, even when focus stays elsewhere.
      teamOpenedSession.current = null;
      if (sessionPanelId === null && active === document.body) returnTo?.focus();
    }
    if (
      (phone || expanded) &&
      ticketId !== null &&
      active instanceof HTMLElement &&
      boardRef.current?.contains(active)
    ) {
      panelRef.current?.focus();
    }
    if (
      !sessionPanelTakesFocus &&
      ticketId === null &&
      previousTicket.current !== null &&
      active === document.body
    ) {
      if (boardHidden) {
        boardRef.current
          ?.querySelector<HTMLAnchorElement>(
            'nav[aria-label="Project views"] a[aria-current="page"]',
          )
          ?.focus();
      } else {
        const cards = boardRef.current?.querySelectorAll<HTMLElement>("[data-ticket-id]");
        const card = Array.from(cards ?? []).find(
          (element) => element.dataset.ticketId === previousTicket.current,
        );
        card?.focus();
      }
    }
    previousTicket.current = ticketId;
    previousSessionPanel.current = sessionPanelId;
    if (sessionPanelIdentity !== null)
      previousSessionWasLead.current = sessionPanelIdentity.is_lead;
  }, [
    ticketId,
    sessionPanelId,
    sessionPanelIdentity,
    phone,
    expanded,
    boardHidden,
    sessionPanelReturnTarget,
  ]);
  // Back's focus is for the entry it lands on, with or without a panel; runs after the above.
  useLayoutEffect(() => {
    chatReturnTakesFocus.current = false;
  }, [location.key]);
  // Leaving a view drops its chat from the link so the target view restores its own.
  function viewHref(view: "home" | "board" | "rules") {
    const next = new URLSearchParams(searchParams);
    if (view === "board") next.delete("tab");
    else next.set("tab", view);
    if (projectViewTab(next.get("tab")) !== panelView) next.delete(PROJECT_PANEL_SESSION_PARAM);
    return `?${next}`;
  }
  // An old `view=files` link opens the Files tool in place, keeping its folder.
  useLayoutEffect(() => {
    const next = withLegacyFilesTool(searchParams);
    if (next) replaceSearchParams(next);
  }, [searchParams, replaceSearchParams]);
  useLayoutEffect(() => {
    if (!ticketOpenedOverTool) return;
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_TOOL_PARAM);
    replaceSearchParams(next);
  }, [ticketOpenedOverTool, searchParams, replaceSearchParams]);
  // Closing a tool focuses its tab first, so focus doesn't drop out with the panel.
  // The URL may still say view=files until the rewrite above lands, so tool changes start from it.
  const closeTool = useCallback(() => {
    // A phone has no rail tab, so focus returns to the project menu that opens its tools.
    const returnTo = phone
      ? document.querySelector<HTMLElement>(`[${PROJECT_ACTIONS_TRIGGER_ATTRIBUTE}]`)
      : toolTabs.current?.querySelector<HTMLElement>('[aria-selected="true"]');
    returnTo?.focus();
    const next = new URLSearchParams(withLegacyFilesTool(searchParams) ?? searchParams);
    next.delete(PROJECT_TOOL_PARAM);
    replaceSearchParams(next);
  }, [phone, searchParams, replaceSearchParams]);
  // Memory's dialog returns focus once it has gone, when its tab is no longer the selected one.
  const memoryReturnTarget = useCallback(
    () =>
      phone
        ? document.querySelector<HTMLElement>(`[${PROJECT_ACTIONS_TRIGGER_ATTRIBUTE}]`)
        : toolTabs.current?.querySelector<HTMLElement>('[role="tab"][aria-label^="Memory"]'),
    [phone],
  );
  const selectTool = useCallback(
    (tool: FactoryProjectToolId | null) => {
      if (tool === null) {
        closeTool();
        return;
      }
      if (tool === "files") useProjectComposerStore.getState().setOpen(false);
      replaceSearchParams(
        projectToolSearch(withLegacyFilesTool(searchParams) ?? searchParams, tool),
      );
    },
    [closeTool, searchParams, replaceSearchParams],
  );
  const openAgentTeams = useCallback(
    (selection = LEAD_IDENTITY_ID) => {
      useProjectComposerStore.getState().setOpen(false);
      const next = agentTeamsSearch(searchParams, selection);
      next.delete(PROJECT_PANEL_SESSION_PARAM);
      next.delete(PROJECT_TOOL_PARAM);
      if (phone || expanded) {
        next.delete(PROJECT_PANEL_TICKET_PARAM);
        next.delete(PROJECT_PANEL_CHAT_PARAM);
      }
      void navigate({ search: `?${next}` });
    },
    [expanded, navigate, phone, searchParams],
  );
  const [previousComposerOpen, setPreviousComposerOpen] = useState(composerOpen);
  if (previousComposerOpen !== composerOpen) {
    setPreviousComposerOpen(composerOpen);
    if (composerOpen) setExpansion((current) => ({ ...current, expanded: false }));
  }
  const boardParams = new URLSearchParams(searchParams);
  boardParams.delete(PROJECT_PANEL_TICKET_PARAM);
  boardParams.delete(PROJECT_PANEL_CHAT_PARAM);
  const boardHref = `?${boardParams}`;
  const returnToNewTicket = useRef(false);
  useEffect(() => {
    if (ticketId === null && returnToNewTicket.current) {
      returnToNewTicket.current = false;
      focusNewTicketTrigger();
    }
  }, [ticketId]);
  const closePanel = useCallback(() => {
    if (ticketId === FACTORY_NEW_TICKET) returnToNewTicket.current = true;
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_PANEL_TICKET_PARAM);
    next.delete(PROJECT_PANEL_CHAT_PARAM);
    replaceSearchParams(next);
  }, [searchParams, replaceSearchParams, ticketId]);
  const ticketAvailabilityChanged = useCallback(
    (available: boolean) => {
      if (ticketPreference === null || !ticketPanelChoice || ticketId === null) return;
      panelRestore.current.unavailableTicket = available ? null : ticketId;
      if (available) {
        if (ticketPreference.read() !== ticketPanelChoice)
          ticketPreference.write(ticketPanelChoice);
      } else {
        ticketPreference.write("");
        if (
          panelRestore.current.restoredTicket === ticketId ||
          restoredView(location.state) === ticketId
        )
          closePanel();
      }
    },
    [ticketPreference, ticketPanelChoice, ticketId, closePanel, location.state],
  );
  const closeSessionPanel = useCallback(() => {
    if (sessionPanelId === null || sessionPanelIdentity === null) return;
    const returnTo = sessionPanelReturnTarget(sessionPanelId, sessionPanelIdentity.is_lead);
    teamOpenedSession.current = null;
    returnTo?.focus();
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_PANEL_SESSION_PARAM);
    replaceSearchParams(next);
  }, [
    searchParams,
    replaceSearchParams,
    sessionPanelId,
    sessionPanelIdentity,
    sessionPanelReturnTarget,
  ]);
  // Closing a chat returns focus to the role card that opened it.
  const [chatReturn, setChatReturn] = useState<{ ticketId: string; sessionId: string } | null>(
    null,
  );
  // Only the chat just closed returns focus: not after another ticket, or another chat opens.
  const [shownChat, setShownChat] = useState(chatSessionId);
  if (shownChat !== chatSessionId) {
    setShownChat(chatSessionId);
    if (chatSessionId !== null) setChatReturn(null);
  }
  if (chatReturn !== null && chatReturn.ticketId !== ticketId) setChatReturn(null);
  const clearChatReturn = useCallback(() => setChatReturn(null), []);
  // A closed chat with no card on show (unlinked, or not loaded) returns focus nowhere, so
  // the target goes once the ticket has rendered rather than waiting for a later card.
  useEffect(() => {
    if (chatReturn === null) return;
    const timer = window.setTimeout(() => {
      // No card took focus back (none matched), so the ticket itself does.
      if (document.activeElement === document.body || document.activeElement === null) {
        document.querySelector<HTMLElement>('[data-testid="factory-ticket-panel"]')?.focus();
      }
      clearChatReturn();
    }, 0);
    return () => window.clearTimeout(timer);
  }, [chatReturn, clearChatReturn]);
  const closeChat = useCallback(() => {
    if (ticketId !== null && chatSessionId !== null)
      setChatReturn({ ticketId, sessionId: chatSessionId });
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_PANEL_CHAT_PARAM);
    replaceSearchParams(next);
  }, [ticketId, chatSessionId, searchParams, replaceSearchParams]);
  useEffect(() => {
    if (ticketId === null && selectedTool === null && sessionPanelId === null) return;
    function closeOnEscape(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.defaultPrevented || isKeyOwningOverlayOpen()) return;
      if (sessionPanelId !== null) {
        event.preventDefault();
        closeSessionPanel();
        return;
      }
      // A tool covering the ticket and its chat closes first.
      if (ticketId === null || toolCoversTicket) {
        if (!(event.target instanceof HTMLElement && isTextEntry(event.target))) {
          event.preventDefault();
          closeTool();
        }
        return;
      }
      // As the sessions board's side panel does, Escape closes a chat from its composer too.
      if (chatSessionId !== null) {
        event.preventDefault();
        closeChat();
      } else if (!(event.target instanceof HTMLElement && isTextEntry(event.target))) {
        event.preventDefault();
        if (expanded && !phone) setExpansion({ ticketId, expanded: false });
        else closePanel();
      }
    }
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [
    ticketId,
    closePanel,
    closeChat,
    chatSessionId,
    expanded,
    phone,
    selectedTool,
    toolCoversTicket,
    closeTool,
    sessionPanelId,
    closeSessionPanel,
  ]);
  const reviewerSetupNeeded = useReviewerSetupNeeded(
    projectId,
    owner,
    settings.data?.review_stage,
    settings.data?.mandate,
  );
  const canManageMandate =
    settings.data !== undefined && teamAccess(owner, settings.data.permission_level).canManage;
  const mandateProposals = usePendingMandateProposalsState(
    projectId,
    canManageMandate,
    settings.data?.beta_available === true,
  );
  // Team setup needs beta; writing a mandate does not.
  const setupEligible = settings.data?.beta_available === true && canManageMandate;
  const { visible: setupVisible, underway: setupUnderway } = useSetupPrompt(
    projectId,
    settings.data?.mandate,
    setupEligible,
  );
  const setupComplete = useSetupKnownComplete(projectId, settings.data?.mandate, setupEligible);
  const mandateEmpty =
    typeof settings.data?.mandate === "string" && settings.data.mandate.trim() === "";
  const proposalWaiting = mandateProposals.known && mandateProposals.count > 0;
  // A setup run still underway may yet bring a mandate, so the missing-mandate notice waits.
  const mandateNotice =
    canManageMandate &&
    mandateProposals.known &&
    (proposalWaiting || (setupVisible === false && !setupUnderway && mandateEmpty));
  // Offer the Space the Lead recorded for Home once setup and mandate proposals are known, so one
  // prompt shows at a time. Older servers send no suggestion, so they show none.
  const homeSpaceSuggestionId =
    setupVisible === false &&
    setupComplete &&
    mandateProposals.known &&
    !mandateNotice &&
    owner &&
    spacesEnabled &&
    settings.data?.beta_available === true &&
    "home_space_id" in settings.data &&
    !settings.data.home_space_id &&
    settings.data.home_space_suggestion_dismissed !== true
      ? (settings.data.home_space_suggestion_id ?? null)
      : null;
  const suggestedSpace = useSpace(homeSpaceSuggestionId);
  // A refetch that finds the Space gone keeps its old data, so the error decides.
  const suggestedHomeSpace =
    suggestedSpace.isError && isSpaceUnavailable(suggestedSpace.error)
      ? null
      : suggestableHomeSpace(suggestedSpace.data);
  // In the Lead's chat, only while its transcript is empty, so it never sits above a setup underway.
  const leadTranscriptEmpty = useLeadTranscriptEmpty(
    sessionPanelIdentity?.is_lead ? sessionPanelId : null,
  );
  // Only while the sender below is mounted, so the command showing or a failure always ends it.
  const setupPending =
    useSetupCommandPending(projectId, sessionPanelIdentity?.is_lead ? sessionPanelId : null) &&
    setupEligible;

  if (settings.isPending) {
    return (
      <FactoryBoardPlaceholder composer={composer}>
        <div className="flex flex-1 justify-center py-10">
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading tickets" />
        </div>
      </FactoryBoardPlaceholder>
    );
  }
  if (settings.isError && settings.data === undefined) {
    return (
      <FactoryBoardPlaceholder composer={composer}>
        <div role="alert" className="flex flex-1 flex-col items-center gap-3 p-6">
          <p className="text-muted-foreground">Couldn’t load this project’s board.</p>
          <Button variant="outline" size="sm" onClick={() => void settings.refetch()}>
            Try again
          </Button>
        </div>
      </FactoryBoardPlaceholder>
    );
  }
  const { stages } = settings.data.stages;
  const reviewStageName = resolveReviewStageName(settings.data);
  const initialStageId = stages[0]?.id ?? "";
  const level = settings.data.permission_level;
  return (
    <FactoryProjectToolsRail
      boardAndTicketRef={boardAndTicketRef}
      innerRef={splitRef}
      tabsRef={toolTabs}
      selectedTool={selectedTool}
      onSelectTool={selectTool}
      ticketPanelWidthPx={toolCoversTicket ? undefined : resize.panelWidth}
      // Covering the ticket, the tool takes Escape before a covered chat's approval can.
      coversTicket={toolCoversTicket}
      unavailableTools={unavailableTools}
      attention={{
        team: [
          teamNeedsResponse && "Needs response",
          reviewerSetupNeeded && REVIEWER_SETUP_ATTENTION,
        ]
          .filter(Boolean)
          .join(", "),
      }}
      onLeadOpen={() => useProjectComposerStore.getState().setOpen(false)}
      renderTool={(tool) =>
        tool === "files" ? (
          <ProjectFilesView
            key={projectId}
            projectId={projectId}
            projectName={projectName}
            canEdit={canEditBoard(level)}
            level={level}
            onClose={closeTool}
          />
        ) : tool === "memory" ? (
          <FactoryProjectMemory
            key={projectId}
            projectId={projectId}
            canEdit={canEditBoard(level)}
            selectedPath={memorySelection?.projectId === projectId ? memorySelection.path : null}
            onSelectPath={(path) => setMemorySelection(path === null ? null : { projectId, path })}
            onClose={closeTool}
            returnFocusTo={memoryReturnTarget}
          />
        ) : tool === "automations" ? (
          <FactoryProjectAutomations
            projectId={projectId}
            projectName={projectName}
            owner={owner}
            focusOnOpen={loadedTool !== "automations"}
            onClose={closeTool}
          />
        ) : (
          <FactoryTeamPanel
            reviewStageName={reviewStageName}
            projectId={projectId}
            reviewerSetupNeeded={reviewerSetupNeeded}
            focusOnOpen={loadedTool !== "team"}
            onClose={closeTool}
            onEditTeam={
              settings.data.beta_available === true
                ? openAgentTeams
                : (memberId) => setTeamDialogMember(memberId ?? LEAD_IDENTITY_ID)
            }
            onOpenSession={(identity) => {
              if (!identity.active_session_id) return;
              teamOpenedSession.current = identity.active_session_id;
              void navigate({
                search: `?${projectBoardSessionPanelSearch(
                  searchParams,
                  identity.active_session_id,
                )}`,
              });
            }}
          />
        )
      }
    >
      <div
        ref={boardRef}
        hidden={!mainAreaVisible}
        className={cn("relative min-h-0 min-w-0 flex-1", mainAreaVisible ? "flex" : "hidden")}
      >
        <CardStatusProvider
          projectId={projectId}
          enabled={settings.data.beta_available === true}
          visible={!boardHidden}
          canEdit={canEditBoard(level)}
          // The Lead links the Home space from its own session, so no event says so: the
          // board's clock looks again while an owner's project has none.
          refreshSettings={
            owner &&
            spacesEnabled &&
            "home_space_id" in settings.data &&
            !settings.data.home_space_id
          }
          // An owner's board keeps a settings connection, so a change made here is pushed.
          watchSettings={owner}
        >
          <TicketCardRelationsProvider>
            <FactoryTicketBoard
              projectId={projectId}
              projectName={projectName}
              kinds={settings.data.work_rules?.kinds}
              // With the Lead's chat open, the setup prompt moves into it, so one shows at a time.
              setupPrompt={
                mandateNotice ? (
                  <div className="mx-4 mb-3">
                    <Alert
                      role="note"
                      aria-label="Project mandate"
                      className="flex flex-wrap items-center gap-3 border-warning/50 bg-warning/10 *:[svg]:translate-y-0 *:[svg]:text-[#8f5c0a] dark:*:[svg]:text-warning"
                    >
                      <CircleAlertIcon aria-hidden className="size-4 shrink-0" />
                      <AlertDescription className="min-w-0 flex-1 font-medium text-foreground">
                        {proposalWaiting
                          ? mandateProposals.count === 1
                            ? "A mandate proposal is waiting."
                            : `${mandateProposals.count} mandate proposals are waiting.`
                          : "No mandate yet. The team has no instructions."}
                      </AlertDescription>
                      <Button size="sm" onClick={() => setRulesDialog("mandate")}>
                        {proposalWaiting ? "Review" : "Write a mandate"}
                      </Button>
                    </Alert>
                  </div>
                ) : setupUnderway ? (
                  <FactorySetupUnderway />
                ) : setupVisible && !sessionPanelIdentity?.is_lead ? (
                  <FactorySetupProject projectId={projectId} placement="board" />
                ) : homeSpaceSuggestionId && suggestedHomeSpace ? (
                  <FactoryHomeSpaceNotice
                    key={`${projectId}:${suggestedHomeSpace.id}`}
                    projectId={projectId}
                    space={suggestedHomeSpace}
                    onChoose={() => setHomeSpaceDialogOpen(true)}
                  />
                ) : null
              }
              viewerId={viewerId}
              restorePanels={restorePanels}
              ownerEligibilityReady={eligibilityViewerId === viewerId}
              ownerCandidatesAvailable={
                canManageShares(level) && settings.data.ticket_owner_handoffs === true
              }
              actionFiltersSupported={
                settings.data.ticket_action_filters?.unknown_counts === true &&
                ["you", "input"].every((needs) =>
                  settings.data!.ticket_action_filters!.needs.includes(needs),
                )
              }
              stages={stages}
              initialStageId={initialStageId}
              canEdit={canEditBoard(level)}
              groupings={ticketGroupings(settings.data)}
              groupingsReported={settings.data.ticket_filter_groups !== undefined}
              searchQuery={searchQuery}
              selectedTicketId={ticketId}
              scrollPaused={boardHidden}
              betaViews={
                phone && settings.data.beta_available === true ? (
                  <FactoryProjectSpend projectId={projectId} />
                ) : null
              }
              viewNavigation={
                settings.data.beta_available === true ? (
                  <nav
                    aria-label="Project views"
                    data-variant="default"
                    className={cn(tabsListVariants(), "h-8 shrink-0")}
                  >
                    {(
                      [
                        ...(homeSpaceId !== null ? ([["home", HouseIcon]] as const) : []),
                        ["board", PanelsTopLeftIcon],
                        ["rules", ScrollTextIcon],
                      ] as const
                    ).map(([view, Icon]) => (
                      <Link
                        key={view}
                        to={viewHref(view)}
                        aria-current={selectedView === view ? "page" : undefined}
                        data-active={selectedView === view ? "" : undefined}
                        className={tabsTriggerClassName("gap-1.5 px-3")}
                        onClick={() => useProjectComposerStore.getState().setOpen(false)}
                      >
                        <Icon className="size-3.5" aria-hidden="true" />
                        {PROJECT_VIEW_LABELS[view]}
                      </Link>
                    ))}
                  </nav>
                ) : null
              }
              homeOpen={homeOpen}
              homeView={
                homeSpaceId !== null ? (
                  <FactoryProjectHomeSpace
                    key={homeSpaceId}
                    projectId={projectId}
                    projectName={projectName}
                    spaceId={homeSpaceId}
                    active={homeOpen && mainAreaVisible}
                    unlinking={unlinkHomeSpace.isPending}
                    onChangeSpace={() => setHomeSpaceDialogOpen(true)}
                    onUnlink={() => setRemoveHomeSpaceFor(homeSpaceId)}
                  />
                ) : null
              }
              rulesOpen={rulesOpen}
              rulesView={
                settings.data.beta_available === true ? (
                  <FactoryProjectRules
                    projectId={projectId}
                    projectName={projectName}
                    active={rulesOpen && mainAreaVisible}
                    viewActive={rulesOpen}
                    settings={settings.data}
                    owner={owner}
                    creatorControls={creatorControls}
                    onMandate={() => setRulesDialog("mandate")}
                    onShare={() => setRulesDialog("share")}
                    onStages={canEditBoard(level) ? () => setRulesDialog("stages") : undefined}
                    onSettings={
                      projectSettingsEditable ? () => setRulesDialog("settings") : undefined
                    }
                    onBackToChat={() => {
                      chatReturnTakesFocus.current = true;
                    }}
                  />
                ) : null
              }
              overlayClearance={overlayClearance}
            />
          </TicketCardRelationsProvider>
        </CardStatusProvider>
        {composer}
      </div>
      {setupEligible && <FactorySetupProjectSender projectId={projectId} />}
      {sessionPanelId !== null && sessionPanelIdentity !== null && (
        <aside
          id="project-session-panel"
          ref={sessionPanelRef}
          tabIndex={-1}
          aria-label={`${sessionPanelIdentity.name} chat`}
          data-escape-owner=""
          className={cn(
            "relative flex min-h-0 min-w-0 flex-col outline-none",
            phone ? "w-full flex-1" : "shrink-0 pt-1 pr-4 pb-4",
          )}
          style={!phone ? { width: sessionResize.panelWidth } : undefined}
        >
          {!phone && (
            <div
              {...sessionResize.handleProps}
              className="absolute inset-y-0 -left-1 z-20 w-2 touch-none cursor-col-resize rounded hover:bg-primary/15 focus-visible:bg-primary/15 focus-visible:outline-2 focus-visible:outline-ring"
            />
          )}
          <ProjectSessionPanel
            sessionId={sessionPanelId}
            panelTitle={sessionPanelIdentity.name}
            notice={
              setupVisible && sessionPanelIdentity.is_lead && leadTranscriptEmpty ? (
                <FactorySetupProject projectId={projectId} placement="chat" />
              ) : undefined
            }
            emptyStatus={setupPending ? LEAD_STARTING_STATUS : undefined}
            back={
              previousPanelIdentity
                ? {
                    label: `Back to ${previousPanelIdentity.name}`,
                    onBack: () => {
                      // The panel stays, so focus does too once this button goes.
                      sessionPanelRef.current?.focus();
                      void navigate(-1);
                    },
                  }
                : undefined
            }
            onClose={closeSessionPanel}
          />
        </aside>
      )}
      {ticketId !== null && (
        <aside
          ref={ticketPanelRef}
          tabIndex={-1}
          aria-label="Ticket"
          data-escape-owner=""
          // On a narrow desktop row the tool stands where the ticket was; a phone's covers it.
          hidden={toolCoversTicket && !phone}
          className={cn(
            "relative flex min-h-0 min-w-0 flex-col",
            toolCoversTicket && !phone && "hidden",
            phone ? "w-full flex-1" : "pt-1 pr-4 pb-4 pl-4",
            !phone && (expanded ? "flex-1" : "shrink-0 pl-0"),
          )}
          style={!phone && !expanded ? { width: resize.panelWidth } : undefined}
        >
          {!phone && !expanded && (
            <div
              {...resize.handleProps}
              className="absolute inset-y-0 -left-1 z-20 w-2 touch-none cursor-col-resize rounded hover:bg-primary/15 focus-visible:bg-primary/15 focus-visible:outline-2 focus-visible:outline-ring"
            />
          )}
          {chatSessionId !== null && (
            <ProjectSessionPanel
              key={chatSessionId}
              sessionId={chatSessionId}
              onClose={closeChat}
            />
          )}
          {/* Kept under the chat so its drafts survive, with its activity (and read marks) paused. */}
          <div
            hidden={chatSessionId !== null}
            className={chatSessionId !== null ? undefined : "contents"}
          >
            {ticketId === FACTORY_NEW_TICKET ? (
              <FactoryNewTicketPanel
                kinds={settings.data.work_rules?.kinds ?? []}
                projectId={projectId}
                canEdit={canEditBoard(level)}
                level={level}
                boardHref={boardHref}
                onClose={closePanel}
                expanded={expanded}
                onExpandedChange={(next) => setExpansion({ ticketId, expanded: next })}
              />
            ) : (
              <FactoryTicketPanel
                key={ticketId}
                kinds={settings.data.work_rules?.kinds}
                projectId={projectId}
                ticketId={ticketId}
                onAvailabilityChange={ticketAvailabilityChanged}
                stages={stages}
                stageSettingsFingerprint={settings.data.stage_settings_fingerprint}
                canEdit={canEditBoard(level)}
                ownerHandoffsAvailable={settings.data.ticket_owner_handoffs === true}
                permissionLevel={level}
                // A chat, or a phone's full-screen tool, covers the ticket's activity.
                activityPaused={chatSessionId !== null || toolMayCoverTicket}
                onClose={closePanel}
                returnFocusSessionId={
                  chatReturn?.ticketId === ticketId ? chatReturn.sessionId : null
                }
                onFocusReturned={clearChatReturn}
                boardHref={boardHref}
                expanded={expanded}
                onExpandedChange={(next) => {
                  if (next) useProjectComposerStore.getState().setOpen(false);
                  setExpansion({ ticketId, expanded: next });
                }}
              />
            )}
          </div>
        </aside>
      )}
      {teamDialogMember !== null && settings.data.beta_available !== true && (
        <FactoryTeamDialog
          reviewStageName={reviewStageName}
          projectId={projectId}
          projectName={projectName}
          access={teamAccess(owner, level)}
          creatorControls={creatorControls}
          initialSelection={teamDialogMember}
          onClose={() => setTeamDialogMember(null)}
        />
      )}
      {rulesDialog === "mandate" && teamAccess(owner, level).canManage && (
        <FactoryMandateDialog
          projectId={projectId}
          projectName={projectName}
          owner={owner}
          onClose={() => setRulesDialog(null)}
        />
      )}
      {rulesDialog === "stages" && settings.data.beta_available === true && canEditBoard(level) && (
        <FactoryStagesDialog
          projectId={projectId}
          creatorControls={creatorControls}
          onClose={() => setRulesDialog(null)}
        />
      )}
      {rulesDialog === "share" &&
        settings.data.beta_available === true &&
        canManageShares(level) && (
          <FactoryShareDialog
            projectId={projectId}
            projectName={projectName}
            owner={owner}
            onClose={() => setRulesDialog(null)}
          />
        )}
      {removeHomeSpaceFor !== null && (
        <FactoryRemoveHomeSpaceDialog
          projectName={projectName}
          pending={unlinkHomeSpace.isPending}
          onClose={() => setRemoveHomeSpaceFor(null)}
          onConfirm={() => unlinkHomeSpace.mutate(removeHomeSpaceFor)}
        />
      )}
      {homeSpaceDialogOpen && settings.data.beta_available === true && owner && spacesEnabled && (
        <FactoryHomeSpaceDialog
          projectId={projectId}
          projectName={projectName}
          onClose={() => setHomeSpaceDialogOpen(false)}
          onSaved={(spaceId) => {
            if (spaceId === null && searchParams.get("tab") === "home") {
              const next = new URLSearchParams(searchParams);
              next.delete("tab");
              replaceSearchParams(next);
            }
          }}
        />
      )}
      {rulesDialog === "settings" &&
        settings.data.beta_available === true &&
        projectSettingsEditable && (
          <ProjectSettingsDialog
            open
            projectId={projectId}
            projectName={projectName}
            onOpenChange={(open) => {
              if (!open) setRulesDialog(null);
            }}
          />
        )}
    </FactoryProjectToolsRail>
  );
});

/** The board's room beside the ticket panel, and the ticket panel's narrowest width. */
const BOARD_MIN_WIDTH_PX = 320;
const TICKET_MIN_WIDTH_PX = 360;

/** How long after a drop a card's click is ignored, so the drop doesn't also open it. */
const DRAG_CLICK_SUPPRESS_MS = 250;

/** Whether the viewer can still filter by *id*: their own, no owner, or any owner the server offers. */
function usableOwner(
  id: string,
  check: {
    viewerId: string | null;
    candidatesAvailable: boolean;
    supported: boolean;
    reported: boolean;
  },
): boolean {
  return (
    (check.supported || !check.reported) &&
    (id === check.viewerId || id === "" || check.candidatesAvailable)
  );
}

export function FactoryTicketBoard({
  betaViews,
  setupPrompt = null,
  viewNavigation,
  homeOpen = false,
  homeView = null,
  rulesOpen,
  rulesView,
  projectId,
  projectName,
  kinds,
  stages,
  initialStageId,
  canEdit,
  groupings,
  groupingsReported,
  actionFiltersSupported = false,
  viewerId = null,
  ownerCandidatesAvailable = false,
  ownerEligibilityReady = true,
  restorePanels,
  searchQuery,
  selectedTicketId,
  scrollPaused,
  overlayClearance,
}: {
  /** A prompt above the lanes for a project that still needs setup. */
  setupPrompt?: ReactNode;
  projectId: string;
  projectName: string;
  stages: FactoryStage[];
  initialStageId: string;
  /** Editors move cards between lanes by dragging them. */
  canEdit: boolean;
  /** Configured kinds; an older settings response may not supply the registry. */
  kinds?: FactoryWorkRules["kinds"];
  /** Groupings the server can page exactly; none hides the Group menu. */
  groupings: TicketGroup[];
  /** Whether the settings list the groups; from a server that omits them, nothing is known. */
  groupingsReported: boolean;
  actionFiltersSupported?: boolean;
  viewerId?: string | null;
  ownerCandidatesAvailable?: boolean;
  ownerEligibilityReady?: boolean;
  restorePanels?: () => void;
  betaViews: ReactNode;
  viewNavigation: ReactNode;
  homeOpen?: boolean;
  homeView?: ReactNode;
  rulesOpen: boolean;
  rulesView: ReactNode;
  /** Already debounced by the caller; raw input stays outside the board. */
  searchQuery: string;
  selectedTicketId: string | null;
  scrollPaused: boolean;
  overlayClearance?: string;
}) {
  const searchTerm = searchQuery;
  const onSearchChange = useProjectTicketSearchNavigation();
  // The URL carries the filters so Back and Forward restore them. A URL that names none uses
  // this viewer's saved choice on this project, which a return by link brings back.
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  const filterKey = viewerId === null ? null : ticketFilterStorageKey(projectId, viewerId);
  const [saved, setSaved] = useState(() => ({
    key: filterKey,
    filters: readSavedTicketFilters(filterKey),
  }));
  if (saved.key !== filterKey) {
    setSaved({ key: filterKey, filters: readSavedTicketFilters(filterKey) });
  }
  const [ownerLimitedKey, setOwnerLimitedKey] = useState<string | null>(null);
  const [ownerFallback, setOwnerFallback] = useState<{
    key: string | null;
    from: string;
    owners: string[];
  } | null>(null);
  // A choice made here stays in force until the URL shows it, even in a render that still reads the old URL.
  const [pendingSelection, setPendingSelection] = useState<{
    key: string | null;
    entry: string;
    search: string;
    filters: TicketFilters;
  } | null>(null);
  const selectionGeneration = useRef(0);
  // The generation of the latest explicit choice, the only kind the board remembers.
  // An explicit choice, from its entry until the URL commits it there; then only that entry counts.
  const explicitSelection = useRef<{
    scope: string | null;
    generation: number;
    search: string;
    from: string;
    to: string | null;
  } | null>(null);
  // The URL's filters belong to the project and viewer the board opened for; a switch drops them.
  const [opened, setOpened] = useState({ projectId, viewerId });
  const openedProjectId = opened.projectId;
  const openedViewerId = opened.viewerId;
  const urlBelongsHere =
    openedProjectId === projectId && (openedViewerId === null || openedViewerId === viewerId);
  const location = useLocation();
  const navigationType = useNavigationType();
  const hasUrlFilters = hasTicketFilterParams(searchParams);
  // A link return takes the saved choice; Back and Forward show the entry's own filters.
  // The arrival is the history entry the board opened on, with the viewer and project it arrived
  // for. Only an in-app push that arrives bare restores the saved choice, once, for that scope.
  const [arrival, setArrival] = useState(() => ({
    key: location.key,
    viewerId,
    projectId,
    restored: false,
  }));
  // A viewer that resolved after the entry arrived is the one it arrived for.
  const currentArrival =
    arrival.key !== location.key
      ? { key: location.key, viewerId, projectId, restored: false }
      : arrival.viewerId === null && viewerId !== null
        ? { ...arrival, viewerId }
        : arrival;
  if (currentArrival !== arrival) setArrival(currentArrival);
  const restoresSaved =
    !hasUrlFilters &&
    navigationType === "PUSH" &&
    currentArrival.projectId === projectId &&
    currentArrival.viewerId === viewerId;
  // Until the saved state catches up with a new key, the saved choice for that key is read directly.
  const savedChoice = useMemo(
    () => (saved.key === filterKey ? saved.filters : readSavedTicketFilters(filterKey)),
    [saved, filterKey],
  );
  const requested = useMemo<TicketFilters>(
    () =>
      hasUrlFilters && urlBelongsHere
        ? ticketFiltersFromSearch(searchParams)
        : restoresSaved
          ? savedChoice
          : { owners: [] },
    [hasUrlFilters, urlBelongsHere, searchParams, restoresSaved, savedChoice],
  );
  const ownerSupported = groupings.includes("owner");
  const kindSupported = groupings.includes("kind");
  const unavailableKind = (kind: string | undefined) =>
    kind !== undefined &&
    ((groupingsReported && !kindSupported) ||
      (kind !== "" && kinds !== undefined && !kinds.some((configured) => configured.id === kind)));
  const kindLost = unavailableKind(requested.kind);
  const savedKindLost = unavailableKind(savedChoice.kind);
  const ownerAllowed =
    requested.owners.every((id) => id === viewerId || id === "") || ownerCandidatesAvailable;
  const actionsAvailable = actionFiltersSupported && viewerId !== null;
  // An owner the viewer can no longer filter by, or owners this server can't filter by, are dropped.
  const ownerLost =
    ownerEligibilityReady &&
    actionsAvailable &&
    requested.owners.length > 0 &&
    ((groupingsReported && !ownerSupported) || !ownerAllowed);
  // The owner the server could keep, applied at once; the URL catches up after the router's transition.
  const fallbackOwners =
    ownerFallback !== null &&
    ownerFallback.key === filterKey &&
    ownerFallback.from === requested.owners.join()
      ? ownerFallback.owners
      : null;
  const pendingFilters =
    pendingSelection !== null &&
    pendingSelection.key === filterKey &&
    pendingSelection.entry === location.key &&
    searchParams.toString() !== pendingSelection.search
      ? pendingSelection.filters
      : null;
  const applied = useMemo<TicketFilters>(
    () =>
      !actionsAvailable
        ? { owners: [] }
        : pendingFilters !== null
          ? {
              needs: pendingFilters.needs,
              kind: kindSupported ? pendingFilters.kind : undefined,
              owners: ownerSupported ? pendingFilters.owners : [],
            }
          : {
              needs: requested.needs,
              kind: kindSupported && !kindLost ? requested.kind : undefined,
              owners: fallbackOwners ?? (ownerSupported && ownerAllowed ? requested.owners : []),
            },
    [
      actionsAvailable,
      pendingFilters,
      ownerSupported,
      ownerAllowed,
      requested,
      fallbackOwners,
      kindSupported,
      kindLost,
    ],
  );
  const appliedRef = useRef(applied);
  appliedRef.current = applied;
  // A late owner-limit reply reads the URL as it is now, not as the render that asked had it.
  const locationKeyRef = useRef(location.key);
  locationKeyRef.current = location.key;
  const searchParamsRef = useRef(searchParams);
  searchParamsRef.current = searchParams;
  const ownerLimited = filterKey !== null && ownerLimitedKey === filterKey;
  const applyFilters = useCallback(
    (next: TicketFilters, explicit = true) => {
      selectionGeneration.current += 1;

      appliedRef.current = next;
      setOwnerLimitedKey(null);
      setOwnerFallback(null);
      const search = withTicketFilters(searchParamsRef.current, next);
      if (explicit) {
        explicitSelection.current = {
          scope: filterKey,
          generation: selectionGeneration.current,
          search: ticketFilterSearch(search),
          from: locationKeyRef.current,
          to: null,
        };
      }
      setPendingSelection({
        key: filterKey,
        entry: locationKeyRef.current,
        search: search.toString(),
        filters: next,
      });
      replaceSearchParams(search);
      if (explicit) {
        writeSavedTicketFilters(filterKey, next);
        setSaved({ key: filterKey, filters: next });
      }
    },
    [replaceSearchParams, filterKey],
  );
  const requestedNeeds = requested.needs;
  const requestedOwnersKey = requested.owners.join();
  const savedFilters = savedChoice;
  const savedOwnersLost =
    ownerEligibilityReady &&
    actionsAvailable &&
    savedFilters.owners.some(
      (id) =>
        !usableOwner(id, {
          viewerId,
          candidatesAvailable: ownerCandidatesAvailable,
          supported: ownerSupported,
          reported: groupingsReported,
        }),
    );
  const requestedKey = JSON.stringify(requested);
  const savedKey = JSON.stringify(savedFilters);
  useEffect(() => {
    if (
      pendingSelection !== null &&
      (pendingSelection.entry !== location.key ||
        searchParams.toString() === pendingSelection.search)
    ) {
      setPendingSelection(null);
    } else if (ownerFallback !== null && ownerFallback.from !== requestedOwnersKey) {
      setOwnerFallback(null);
    } else if (openedViewerId === null && viewerId !== null) {
      // The board opened before identity resolved; the viewer it resolves to is its own.
      setOpened({ projectId: openedProjectId, viewerId });
    } else if (ownerLost) {
      // Owners this board can't filter by leave the URL; the remembered choice is only saved by
      // an explicit change.
      replaceSearchParams(withTicketFilters(searchParams, { ...requested, owners: [] }));
    } else if (kindLost || (searchParams.has("kind") && requested.kind === undefined)) {
      replaceSearchParams(withTicketFilters(searchParams, { ...requested, kind: undefined }));
    } else if (savedKindLost) {
      const kept = { ...savedFilters, kind: undefined };
      writeSavedTicketFilters(filterKey, kept);
      setSaved({ key: filterKey, filters: kept });
    } else if (savedOwnersLost) {
      // An owner the viewer can no longer filter by also leaves the remembered choice, so it
      // doesn't return when eligibility does. Needs are kept as they were saved.
      const kept: TicketFilters = {
        ...savedFilters,
        owners: savedFilters.owners.filter((id) =>
          usableOwner(id, {
            viewerId,
            candidatesAvailable: ownerCandidatesAvailable,
            supported: ownerSupported,
            reported: groupingsReported,
          }),
        ),
      };
      writeSavedTicketFilters(filterKey, kept);
      setSaved({ key: filterKey, filters: kept });
    } else if (hasUrlFilters && !urlBelongsHere) {
      // Another project's or viewer's URL filters are replaced by this board's applied choice,
      // and only once the URL shows that choice does this board own its filters.
      const wanted = withTicketFilters(searchParams, appliedRef.current);
      if (wanted.toString() !== searchParams.toString()) {
        replaceSearchParams(wanted);
      } else if (openedProjectId !== projectId || openedViewerId !== viewerId) {
        setOpened({ projectId, viewerId });
      }
    } else if (!urlBelongsHere) {
      // A URL without filters owes nothing to another project or viewer, so this one adopts it.
      setOpened({ projectId, viewerId });
    } else if (restoresSaved && !arrival.restored && hasTicketFilters(appliedRef.current)) {
      setArrival({ ...arrival, restored: true });
      // A return that names no filters takes the saved choice into the URL, so Back keeps it.
      replaceSearchParams(withTicketFilters(searchParams, appliedRef.current));
    } else {
      // Restore panels after filters settle, so their URL replacements keep both choices.
      restorePanels?.();
    }
  }, [
    searchParams,
    replaceSearchParams,
    filterKey,
    projectId,
    viewerId,
    openedProjectId,
    openedViewerId,
    ownerFallback,
    requestedOwnersKey,
    pendingSelection,
    location.key,
    hasUrlFilters,
    urlBelongsHere,
    actionsAvailable,
    savedFilters,
    restoresSaved,
    navigationType,
    ownerLost,
    savedOwnersLost,
    kindLost,
    savedKindLost,
    requested,
    ownerCandidatesAvailable,
    ownerSupported,
    groupingsReported,
    requestedNeeds,
    requestedKey,
    savedKey,
    arrival,
    restorePanels,
  ]);
  const selectionAtRequest = selectionGeneration.current;
  // The choice commits to the entry its replace lands on; any other entry ends it.
  const explicit = explicitSelection.current;
  // A viewer or project change, with or without a navigation, ends the choice.
  if (explicit !== null && explicit.scope !== filterKey) explicitSelection.current = null;
  if (explicit !== null && explicit.scope === filterKey) {
    if (explicit.to === null) {
      if (location.key !== explicit.from) {
        // Only the board's own replace commits the choice; another navigation ends it.
        if (navigationType === "REPLACE" && ticketFilterSearch(searchParams) === explicit.search)
          explicit.to = location.key;
        else if (pendingFilters === null) explicitSelection.current = null;
      }
    } else if (location.key !== explicit.to) {
      // The board's own REPLACE that keeps the viewer, the project and the filters keeps the choice.
      const keeps =
        navigationType === "REPLACE" &&
        explicit.scope === filterKey &&
        ticketFilterSearch(searchParams) === explicit.search;
      if (keeps) explicit.to = location.key;
      else if (location.key !== explicit.from) explicitSelection.current = null;
    }
  }
  const actions = useMemo<TicketActions>(
    () =>
      actionsAvailable
        ? {
            needs: applied.needs,
            kind: searchTerm === "" ? applied.kind : undefined,
            owner: applied.owners.length ? applied.owners.slice().sort() : undefined,
            onUnsupportedOwnerFilter: () => {
              // A reply for a request made before any newer choice is out of date.
              if (
                selectionGeneration.current !== selectionAtRequest ||
                applied.owners.length < 2 ||
                appliedRef.current.owners.join() !== applied.owners.join()
              )
                return;
              const kept = applied.owners.slice(0, 1);
              // Only a trim of an explicit choice is remembered; a link's owners never are.
              // Checked again now: a navigation since the request may have ended the choice.
              const explicitNow = isExplicitNow(
                explicitSelection.current,
                selectionAtRequest,
                locationKeyRef.current,
                searchParamsRef.current,
              );
              applyFilters({ needs: appliedRef.current.needs, owners: kept }, explicitNow);
              setOwnerFallback({ key: filterKey, from: applied.owners.join(), owners: kept });
              setOwnerLimitedKey(filterKey);
            },
          }
        : {},
    [actionsAvailable, applied, selectionAtRequest, applyFilters, filterKey, searchTerm],
  );
  const viewKey = factoryKeys.boardView(projectId, viewerId, actions);
  const viewId = JSON.stringify(viewKey);
  const [chosenGroup, setChosenGroup] = useState<TicketGroup | null>(null);
  // A grouping the server says it no longer offers is dropped, so it doesn't come back by
  // itself; settings without the list (an older replica, say) only hide it meanwhile.
  const offered = chosenGroup !== null && groupings.includes(chosenGroup);
  if (chosenGroup !== null && !offered && groupingsReported) setChosenGroup(null);
  const conflicts = ticketFilterRestrictions(applied, null, false);
  const group = offered && !(chosenGroup === "owner" && conflicts.groupOwner) ? chosenGroup : null;
  const restrictions = ticketFilterRestrictions(applied, group, searchTerm !== "");
  const onKindRefused = useRefreshSettingsOnRefusal(projectId);
  const kindCounts = useQuery({
    queryKey:
      actions.kind === undefined
        ? [...viewKey, "kind-filter", "inactive-counts"]
        : [...viewKey, "group", "kind", "counts", "shared", [actions.kind]],
    queryFn: ({ signal }) =>
      getTicketCounts(projectId, "kind", [actions.kind ?? ""], signal, actions),
    enabled: actions.kind !== undefined,
    // Kept counts show at once when the board comes back, then refresh.
    staleTime: 0,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  useReportRefusal(kindCounts.error, onKindRefused, "kind");
  const summary = useQuery({
    queryKey: [...viewKey, "summary", actionFiltersSupported ? searchTerm : ""],
    enabled: actions.kind === undefined,
    queryFn: ({ signal }) =>
      getTicketSummary(
        projectId,
        actions,
        actionFiltersSupported && searchTerm ? searchTerm : undefined,
        signal,
      ),
    staleTime: 0,
  });
  const stageCounts =
    actions.kind === undefined
      ? summary.data?.stages
      : kindCounts.data?.lanes.find((lane) => lane.value === actions.kind)?.stages;
  const counts = new Map((stageCounts ?? []).map((stage) => [stage.id, stage]));
  // Several end stages fold into one Finished strip; one end stage is an ordinary lane.
  const ends = endStages(stages);
  const phone = useIsMobileViewport();
  // Phones show one lane at a time, so their search results stay a list.
  const [searchLayout, setSearchLayout] = useState<"board" | "list">("board");
  const searchInLanes = searchTerm !== "" && !phone && searchLayout === "board";
  const [dragged, setDragged] = useState<Ticket | null>(null);
  const activeTicket = useRef<Ticket | null>(null);
  const pendingDrag = useRef(false);
  // A drag shows the end lanes, so a card can be dropped on the one it should finish as.
  const fold = useFinishedFold({ ends, searching: searchTerm !== "", holdOpen: dragged !== null });
  const { folded } = fold;
  const shown = folded ? stages.filter((stage) => !ends.includes(stage)) : stages;
  const dragEndedAt = useRef(Number.NEGATIVE_INFINITY);
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 5 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
  );
  const queryClient = useQueryClient();
  // The same stage write as the panel's picker, which stays the keyboard way to move a ticket.
  const move = useMutation({
    mutationFn: ({ ticket, stageId }: { ticket: Ticket; stageId: string }) =>
      updateTicket(projectId, ticket.id, { stage_id: stageId }),
    onSettled: (_result, _error, { ticket }) => {
      void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      void queryClient.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, ticket.id) });
    },
  });
  const tabOpen = homeOpen || rulesOpen;
  // Phones show one stage at a time, so there's nowhere to drag a card to.
  const dragEnabled = canEdit && searchTerm === "" && !phone && !tabOpen;
  // A move in flight holds further drags, so its result or refusal is the one shown.
  const dragHeld = move.isPending;
  const [preferences, setCollapsed] = useLanePreferences(projectId);
  const laneRow = useRef<HTMLDivElement>(null);
  const collapsed =
    searchTerm === "" && !phone
      ? collapsedLanes(
          shown.map((stage) => stage.id),
          preferences,
        )
      : new Set<string>();
  // A drag reveals folded end lanes as strips that take drops; open lanes stay open.
  if (dragged !== null && !fold.expanded && ends.length > 1) {
    for (const stage of ends) collapsed.add(stage.id);
  }
  const dragScope = useRef(viewId);
  useLayoutEffect(() => {
    if (searchTerm === "" && dragScope.current === viewId) return;
    dragScope.current = viewId;
    if (pendingDrag.current || activeTicket.current !== null) {
      // dnd-kit checks code and detaches the orphaned sensor before the next pointer event.
      document.dispatchEvent(new KeyboardEvent("keydown", { code: "Escape" }));
    }
    pendingDrag.current = false;
    activeTicket.current = null;
    setDragged(null);
  }, [searchTerm, viewId]);
  // Collapsing or opening a lane swaps its control, so focus follows to the new one.
  const refocusLane = useRef<string | null>(null);
  useEffect(() => {
    const laneId = refocusLane.current;
    if (laneId === null) return;
    refocusLane.current = null;
    laneRow.current
      ?.querySelector<HTMLElement>(`[data-lane-toggle="${CSS.escape(laneId)}"]`)
      ?.focus();
  });
  const toggleLane = useCallback(
    (laneId: string, collapse: boolean) => {
      refocusLane.current = laneId;
      setCollapsed(laneId, collapse);
    },
    [setCollapsed],
  );
  const suppressCardClick = useCallback(
    () => Date.now() - dragEndedAt.current < DRAG_CLICK_SUPPRESS_MS,
    [],
  );
  const [phoneLane, pickPhoneLane] = usePhoneLane(
    projectId,
    stages.map((stage) => stage.id),
  );
  const firstLaneAction = useMemo(
    () =>
      canEdit ? (
        <FactoryNewTicketTrigger
          appearance="lane"
          onOpen={() => useProjectComposerStore.getState().setOpen(false)}
        />
      ) : undefined,
    [canEdit],
  );
  const toolbar = (
    <div
      role="region"
      aria-label="Board controls"
      className="flex shrink-0 flex-wrap items-center gap-2 px-4 pb-3"
    >
      {viewNavigation}
      <ProjectBoardSearch
        compact
        factory
        label="Search tickets"
        mobileProjectId={projectId}
        onQueryChange={onSearchChange}
      />
      {!tabOpen && (
        <div className="order-last ml-auto flex items-center gap-2">
          {/* Owner and Needs apply during search; Kind stays selected for when search clears. */}
          {/* The menu's clear makes two changes in one event, so each reads the latest choice. */}
          {actionFiltersSupported && viewerId !== null && (
            <TicketFilterMenu
              key={`${projectId}:${viewerId}`}
              projectId={projectId}
              viewerId={viewerId}
              needs={actions.needs}
              onNeedsChange={(needs) => applyFilters({ ...appliedRef.current, needs })}
              ownerIds={applied.owners}
              onOwnerChange={(owners) => applyFilters({ ...appliedRef.current, owners })}
              kind={applied.kind}
              kinds={kinds}
              onKindChange={(kind) => applyFilters({ ...appliedRef.current, kind })}
              kindAvailable={kindSupported}
              restrictions={restrictions}
              ownerAvailable={ownerSupported}
              ownerCandidatesAvailable={ownerCandidatesAvailable}
            />
          )}
          {/* Search results page by relevance, not by group, so grouping applies once search clears. */}
          {searchTerm === "" && groupings.length > 0 && (
            <TicketGroupMenu
              groupings={groupings}
              group={group}
              onChange={setChosenGroup}
              restrictions={restrictions}
            />
          )}
          {searchTerm !== "" && !phone && (
            <Tabs
              value={searchLayout}
              onValueChange={(value) => setSearchLayout(value as "board" | "list")}
            >
              <TabsList aria-label="Search results layout" className="h-8">
                <TabsTrigger value="board" className="gap-1.5 px-3">
                  <PanelsTopLeftIcon className="size-3.5" aria-hidden="true" />
                  Board
                </TabsTrigger>
                <TabsTrigger value="list" className="gap-1.5 px-3">
                  <ListIcon className="size-3.5" aria-hidden="true" />
                  List
                </TabsTrigger>
              </TabsList>
            </Tabs>
          )}
        </div>
      )}
      {betaViews}
      {ownerLimited && (
        <p role="status" className="text-sm text-muted-foreground">
          This server can filter by one owner at a time. Kept the first selected owner.
        </p>
      )}
      {/* A move a newer one replaced while it waited out a rate limit hasn't failed. */}
      {move.isError && !isSupersededWrite(move.error) && (
        <p role="alert" className="text-sm text-destructive">
          Couldn’t move {move.variables?.ticket.title}: {writeErrorMessage(move.error)}
        </p>
      )}
    </div>
  );
  const groupedUnread = useMemo<string[]>(() => [], []);
  const renderGroupedCards = useCallback(
    (tickets: Ticket[], emptyLabel: string, stage: FactoryStage) => (
      <TicketCards
        tickets={tickets}
        desktopPresentation={!phone}
        // Read markers page by stage only, so filtered cells show none, as search does.
        unread={groupedUnread}
        cancelled={stageOutcome(stages, stage) === "cancelled"}
        kinds={kinds}
        selectedTicketId={selectedTicketId}
        emptyLabel={emptyLabel}
      />
    ),
    [phone, groupedUnread, stages, kinds, selectedTicketId],
  );
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      {toolbar}
      {/* Hidden, not unmounted, under a tab, so a click's send survives a tab switch. */}
      {setupPrompt !== null && <div hidden={tabOpen}>{setupPrompt}</div>}
      <div
        key={viewId}
        hidden={tabOpen}
        className={tabOpen ? "hidden" : "flex min-h-0 flex-1 flex-col"}
      >
        {renderBoard()}
      </div>
      <div hidden={!homeOpen} className={homeOpen ? "flex min-h-0 flex-1 flex-col" : "hidden"}>
        {homeView}
      </div>
      <div hidden={!rulesOpen} className={rulesOpen ? "flex min-h-0 flex-1 flex-col" : "hidden"}>
        {rulesView}
      </div>
    </div>
  );
  /** The loaded matches in their stage lanes; drag stays off, since a move could drop a card. */
  function renderSearchLanes(results: TicketSearchResult[], more: boolean) {
    return (
      <div
        role="region"
        aria-label={`${projectName} ticket board`}
        data-testid="factory-ticket-search-board"
        className="-mx-4 flex min-h-0 flex-1 justify-center-safe gap-4 overflow-x-auto overflow-y-hidden px-4"
      >
        {stages.map((stage) => {
          const matches = results.filter((ticket) => ticket.stage_id === stage.id);
          // Search-aware totals come from the summary; older servers count what's loaded.
          const count = counts.get(stage.id);
          const countLabel = actionFiltersSupported
            ? count && formatTicketCount(count)
            : `${matches.length}${more ? "+" : ""}`;
          return (
            <LaneShell key={stage.id} stage={stage} countLabel={countLabel}>
              <TicketCards
                tickets={matches}
                desktopPresentation
                // Read markers page by stage only, so search shows none.
                unread={groupedUnread}
                cancelled={stageOutcome(stages, stage) === "cancelled"}
                kinds={kinds}
                selectedTicketId={selectedTicketId}
                emptyLabel="No matches"
              />
            </LaneShell>
          );
        })}
      </div>
    );
  }
  function renderBoard() {
    if (searchTerm === "" && group !== null) {
      return (
        <div ref={fold.scope} className="flex min-h-0 min-w-0 flex-1 flex-col">
          <FactoryTicketGroups
            key={group}
            actions={actions}
            viewerId={viewerId}
            projectId={projectId}
            projectName={projectName}
            // Folded end stages get no column, so their cells aren't mounted and read nothing.
            stages={shown}
            finished={folded ? { stages: ends, onOpen: fold.open } : undefined}
            foldControlFor={fold.foldControlFor}
            group={group}
            kinds={kinds}
            stageCounts={counts}
            renderCards={renderGroupedCards}
            overlayClearance={overlayClearance}
          />
        </div>
      );
    }
    if (searchTerm !== "") {
      return (
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          <FactoryTicketSearchResults
            actions={actions}
            viewerId={viewerId}
            count={
              actionFiltersSupported && summary.data
                ? sumTicketCounts(summary.data.stages)
                : undefined
            }
            serverTotals={actionFiltersSupported}
            projectId={projectId}
            query={searchTerm}
            stages={stages}
            selectedTicketId={selectedTicketId}
            overlayClearance={overlayClearance}
            renderLanes={searchInLanes ? renderSearchLanes : undefined}
          />
        </div>
      );
    }
    return (
      <div ref={fold.scope} className="flex min-h-0 min-w-0 flex-1 flex-col">
        <DndContext
          sensors={sensors}
          onDragPending={() => {
            pendingDrag.current = true;
          }}
          onDragAbort={() => {
            pendingDrag.current = false;
          }}
          onDragStart={({ active }) => {
            pendingDrag.current = false;
            move.reset();
            activeTicket.current = (active.data.current?.ticket as Ticket | undefined) ?? null;
            setDragged(activeTicket.current);
          }}
          onDragCancel={() => {
            pendingDrag.current = false;
            activeTicket.current = null;
            setDragged(null);
          }}
          onDragEnd={({ over }) => {
            pendingDrag.current = false;
            const ticket = activeTicket.current;
            activeTicket.current = null;
            setDragged(null);
            dragEndedAt.current = Date.now();
            const stageId = over?.data.current?.stageId as string | undefined;
            if (ticket && stageId && stageId !== ticket.stage_id) move.mutate({ ticket, stageId });
          }}
        >
          <div
            role="region"
            aria-label={`${projectName} ticket board`}
            ref={laneRow}
            data-testid="factory-ticket-board"
            className={
              phone
                ? "flex min-h-0 flex-1 flex-col"
                : "flex min-h-0 flex-1 justify-center-safe gap-4 overflow-x-auto overflow-y-hidden px-4 pb-4"
            }
          >
            {phone && phoneLane !== null ? (
              <LaneTabs
                lanes={stages.map((stage) => {
                  const count = counts.get(stage.id);
                  return {
                    id: stage.id,
                    label: (
                      <span className="flex items-center gap-1.5">
                        <StageIcon stage={stage} />
                        {stage.name}
                      </span>
                    ),
                    count: count && formatTicketCount(count),
                  };
                })}
                value={phoneLane}
                onValueChange={pickPhoneLane}
                componentId="factory_board.lane_tabs"
                testIdPrefix="factory-lane-tab-"
                renderLane={(laneId) => {
                  const stage = stages.find((candidate) => candidate.id === laneId)!;
                  return (
                    <TicketLane
                      onKindRefused={onKindRefused}
                      actions={actions}
                      viewerId={viewerId}
                      inTab
                      scrollPaused={scrollPaused}
                      projectId={projectId}
                      stage={stage}
                      countLabel={undefined}
                      cancelled={stageOutcome(stages, stage) === "cancelled"}
                      kinds={kinds}
                      emptyLabel={emptyLaneLabel(stage, initialStageId)}
                      emptyAction={stage.id === initialStageId ? firstLaneAction : undefined}
                      selectedTicketId={selectedTicketId}
                      overlayClearance={overlayClearance}
                    />
                  );
                }}
              />
            ) : (
              shown.map((stage) => {
                const count = counts.get(stage.id);
                const cancelled = stageOutcome(stages, stage) === "cancelled";
                return (
                  <TicketLane
                    onKindRefused={onKindRefused}
                    actions={actions}
                    viewerId={viewerId}
                    key={stage.id}
                    scrollPaused={scrollPaused}
                    projectId={projectId}
                    stage={stage}
                    countLabel={count && formatTicketCount(count)}
                    cancelled={cancelled}
                    kinds={kinds}
                    emptyLabel={emptyLaneLabel(stage, initialStageId)}
                    emptyAction={stage.id === initialStageId ? firstLaneAction : undefined}
                    onFold={fold.foldControlFor(stage)}
                    collapsed={collapsed.has(stage.id)}
                    onCollapsedChange={toggleLane}
                    draggable={dragEnabled}
                    dragHeld={dragHeld}
                    suppressClick={suppressCardClick}
                    selectedTicketId={selectedTicketId}
                    overlayClearance={overlayClearance}
                  />
                );
              })
            )}
            {folded && !(phone && searchTerm === "") && (
              <FinishedStrip stages={ends} counts={counts} onOpen={fold.open} />
            )}
          </div>
          <DragOverlay dropAnimation={null}>
            {dragged && (
              <div className="w-64 rotate-1 shadow-xl">
                <TicketCard
                  ticket={dragged}
                  unread={false}
                  cancelled={false}
                  selected={false}
                  kinds={kinds}
                  desktopPresentation
                  dragPreview
                />
              </div>
            )}
          </DragOverlay>
        </DndContext>
      </div>
    );
  }
}

/** Folded end lanes: their total, each stage's count in the label, and a way to open them. */
function FinishedStrip({
  stages,
  counts,
  onOpen,
}: {
  stages: FactoryStage[];
  counts: ReadonlyMap<string, StageCount>;
  onOpen: () => void;
}) {
  const { total, label } = finishedSummary(stages, counts);
  return (
    <section
      aria-label="Finished"
      data-testid="factory-lane-finished"
      className={cn("relative flex w-12 shrink-0 flex-col items-center py-2", LANE_DIVIDER_CLASS)}
    >
      <Button
        variant="ghost"
        data-open-finished=""
        aria-label={`Finished: ${label}`}
        title={label}
        className="h-auto flex-col gap-2 px-1 py-2 text-sm font-medium text-muted-foreground"
        onClick={onOpen}
      >
        <ChevronsLeftRightIcon aria-hidden />
        <span className="[writing-mode:vertical-rl]">Finished</span>
        {total !== undefined && <span className="tabular-nums">{total}</span>}
      </Button>
    </section>
  );
}

/**
 * Markers read before a ticket was marked seen, with the seen positions acknowledged
 * while the read was in flight, so a late answer can't bring back a cleared dot.
 */
function withSeenAcknowledgedSince(
  markers: TicketReadState[],
  before: TicketSeenAcknowledgements | undefined,
  after: TicketSeenAcknowledgements | undefined,
): TicketReadState[] {
  if (after === undefined || after === before) return markers;
  return markers.map((marker) => {
    const acknowledged = after[marker.ticket_id];
    if (acknowledged === undefined || acknowledged === before?.[marker.ticket_id]) return marker;
    const seen = Math.max(marker.seen_position ?? -1, acknowledged);
    return { ...marker, seen_position: seen, unread: marker.last_position > seen };
  });
}

/** A page's markers, and `publish` to call once they are cached with their tickets. */
interface PageMarkers {
  data: TicketReadState[];
  deferred: boolean;
  publish?: () => void;
}

const TicketLane = memo(function TicketLane({
  onKindRefused,
  actions,
  viewerId,
  projectId,
  stage,
  countLabel,
  cancelled,
  emptyLabel,
  emptyAction,
  onFold,
  collapsed = false,
  onCollapsedChange,
  draggable = false,
  dragHeld = false,
  suppressClick,
  kinds,
  inTab = false,
  scrollPaused = false,
  selectedTicketId,
  overlayClearance,
}: {
  onKindRefused: () => void;
  actions: TicketActions;
  viewerId: string | null;
  projectId: string;
  stage: FactoryStage;
  countLabel: string | undefined;
  cancelled: boolean;
  emptyLabel: string;
  emptyAction?: ReactNode;
  /** Folds this and the other end lanes back into the Finished strip. */
  onFold?: () => void;
  /** Shown as a narrow strip, with its count and a way to open it. */
  collapsed?: boolean;
  onCollapsedChange?: (laneId: string, collapsed: boolean) => void;
  /** Its cards can be dragged to another lane. */
  draggable?: boolean;
  /** Dragging waits, as for a move still in flight. */
  dragHeld?: boolean;
  suppressClick?: () => boolean;
  kinds?: FactoryWorkRules["kinds"];
  /** Fills a phone's lane tab, whose trigger already names it. */
  inTab?: boolean;
  scrollPaused?: boolean;
  selectedTicketId: string | null;
  overlayClearance?: string;
}) {
  const queryClient = useQueryClient();
  const readKey = useMemo(
    () => [...factoryKeys.boardReadState(projectId, viewerId), stage.id],
    [projectId, viewerId, stage.id],
  );
  // Keep the small marker snapshots through view switches, with normal inactive retention.
  useQuery<TicketReadPages>({ queryKey: readKey, queryFn: skipToken });
  const seenKey = useMemo(
    () => factoryKeys.boardSeenAcknowledgements(projectId, viewerId),
    [projectId, viewerId],
  );
  // Kept while the lane shows, so a recovery read can't outlive the acknowledgements it checks.
  useQuery<TicketSeenAcknowledgements>({
    queryKey: seenKey,
    queryFn: skipToken,
    notifyOnChangeProps: [],
  });
  // The lane's view as text: `actions` is a new object each render, but its key is not.
  const laneKeyText = JSON.stringify([
    ...factoryKeys.boardView(projectId, viewerId, actions),
    "lane",
    stage.id,
  ]);
  const laneKey = useMemo<unknown[]>(() => JSON.parse(laneKeyText), [laneKeyText]);
  // Pages whose markers were not read during a rate-limit window: [lane view, cursor], as text.
  const unreadPages = useRef(new Set<string>());
  // Bumped when an ordinary read's markers are cached, so an older recovery read of that page
  // is dropped instead of overwriting them. A failed read or ticket list keeps the page queued.
  const markerReadGenerations = useRef(new Map<string, number>());
  const bumpMarkerReadGeneration = (pending: string) =>
    markerReadGenerations.current.set(
      pending,
      (markerReadGenerations.current.get(pending) ?? 0) + 1,
    );
  // A page's markers: cached ones stay during a rate-limit window, and uncached ones are
  // deferred until the window's end (the recovery below) rather than sent now.
  const readMarkers = (
    cursor: string | null,
    cached: TicketReadState[] | undefined,
  ): Promise<PageMarkers> => {
    const pending = JSON.stringify([laneKeyText, cursor]);
    if (rateLimitRemainingMs() > 0) {
      // Cached markers can go stale during the window, so the recovery reads them again,
      // and the page takes whatever is cached once its tickets load.
      unreadPages.current.add(pending);
      return Promise.resolve({ data: cached ?? [], deferred: true });
    }
    return getReadState(projectId, stage.id, cursor).then(
      (page) => ({
        data: page.data,
        deferred: false,
        publish: () => {
          unreadPages.current.delete(pending);
          bumpMarkerReadGeneration(pending);
        },
      }),
      () => {
        unreadPages.current.add(pending);
        return { data: [], deferred: true };
      },
    );
  };
  useEffect(() => {
    // Cleared when the lane changes view or unmounts, so a late read patches nothing.
    let current = true;
    const unregister = registerRateLimitRecovery(async () => {
      for (const pending of [...unreadPages.current]) {
        // An early success can lift the page before its window ends, and another request
        // can open a new one between reads; the reads wait for the end.
        if (rateLimitRemainingMs() > 0) return false;
        const [view, cursor] = JSON.parse(pending) as [string, string | null];
        // Pages recorded for another project or filter are not this view's to read.
        if (view !== laneKeyText) {
          unreadPages.current.delete(pending);
          continue;
        }
        const refusalsBefore = rateLimitRefusalCount();
        const acknowledgedBefore = queryClient.getQueryData<TicketSeenAcknowledgements>(seenKey);
        const generationBefore = markerReadGenerations.current.get(pending);
        // Sequential by design: stop at the first read the server refuses again.
        // oxlint-disable-next-line no-await-in-loop
        const page = await getReadState(projectId, stage.id, cursor).catch(() => null);
        if (!current) return false;
        if (page === null) {
          if (rateLimitRefusalCount() > refusalsBefore) return true;
          continue;
        }
        // A newer ordinary read of this page succeeded meanwhile; its markers win.
        if (markerReadGenerations.current.get(pending) !== generationBefore) continue;
        unreadPages.current.delete(pending);
        const markers = withSeenAcknowledgedSince(
          page.data,
          acknowledgedBefore,
          queryClient.getQueryData<TicketSeenAcknowledgements>(seenKey),
        );
        queryClient.setQueryData<TicketReadPages>(readKey, (previous) => ({
          ...previous,
          [JSON.stringify(cursor)]: markers,
        }));
        queryClient.setQueryData<InfiniteData<LanePage>>(
          laneKey,
          (lanes) =>
            lanes && {
              ...lanes,
              pages: lanes.pages.map((lanePage, index) =>
                lanes.pageParams[index] === cursor
                  ? {
                      ...lanePage,
                      readState: markers,
                      unread: markers.filter((read) => read.unread).map((read) => read.ticket_id),
                    }
                  : lanePage,
              ),
            },
        );
      }
      return false;
    });
    return () => {
      current = false;
      unregister();
    };
  }, [queryClient, projectId, stage.id, readKey, seenKey, laneKey, laneKeyText]);
  // A lane shown or opened again keeps only its cached first page, which refreshes at once;
  // later pages load again on scroll, with cursors from that fresh page.
  const restored = useRef<{ key: string | null; updatedAt?: number }>({ key: null });
  const restoreKey = collapsed ? null : laneKeyText;
  if (restored.current.key !== restoreKey) {
    const cached = queryClient.getQueryState<InfiniteData<LanePage>>(laneKey);
    restored.current = {
      key: restoreKey,
      updatedAt: cached?.data ? cached.dataUpdatedAt : undefined,
    };
    if (restoreKey !== null && cached?.data && cached.data.pages.length > 1) {
      queryClient.setQueryData<InfiniteData<LanePage>>(
        laneKey,
        { pages: cached.data.pages.slice(0, 1), pageParams: cached.data.pageParams.slice(0, 1) },
        { updatedAt: cached.dataUpdatedAt },
      );
    }
  }
  const lane = useInfiniteQuery({
    queryKey: laneKey,
    staleTime: 0,
    queryFn: async ({ pageParam, signal }): Promise<LanePage> => {
      // Both read the same page of the stage, so each card gets its read marker.
      const cursorKey = JSON.stringify(pageParam);
      const cachedReads = queryClient.getQueryData<TicketReadPages>(readKey)?.[cursorKey];
      const [tickets, reads] = await Promise.all([
        listTickets(projectId, stage.id, pageParam, actions, signal),
        actions.needs || actions.owner !== undefined || actions.kind !== undefined
          ? Promise.resolve<PageMarkers>({ data: [], deferred: false })
          : readMarkers(pageParam, cachedReads),
      ]);
      signal.throwIfAborted();
      // A deferred read takes what the window-end recovery stored while the tickets loaded.
      const markers = reads.deferred
        ? (queryClient.getQueryData<TicketReadPages>(readKey)?.[cursorKey] ?? cachedReads ?? [])
        : reads.data;
      if (!reads.deferred && reads.data.length > 0 && reads.data !== cachedReads) {
        queryClient.setQueryData<TicketReadPages>(readKey, (previous) => ({
          ...previous,
          [cursorKey]: reads.data,
        }));
      }
      // Only once the markers are cached does a recovery read of this page yield to them.
      reads.publish?.();
      return {
        tickets: tickets.data,
        readState: markers,
        unread: markers.filter((read) => read.unread).map((read) => read.ticket_id),
        next_cursor: tickets.next_cursor,
      };
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    // A strip shows only the stage's count, so its cards load once it opens.
    enabled: !collapsed,
    // As in grouped cells, a Kind refusal such as a 409 isn't retried.
    ...(actions.kind === undefined
      ? {}
      : {
          retry: (failures: number, error: Error) => failures < 3 && isRetryableRequestError(error),
        }),
  });
  useReportRefusal(actions.kind !== undefined ? lane.error : null, onKindRefused, "kind");
  // Cards can sit in their old lanes until the first refresh after a restore lands.
  const refreshing = lane.isRefetching && lane.dataUpdatedAt === restored.current.updatedAt;
  const pages = lane.data?.pages;
  const tickets = useMemo(() => pages?.flatMap((page) => page.tickets) ?? [], [pages]);
  const unread = useMemo(() => pages?.flatMap((page) => page.unread) ?? [], [pages]);
  let content: ReactNode = (
    <TicketCards
      desktopPresentation={!inTab}
      tickets={tickets}
      unread={unread}
      cancelled={cancelled}
      draggable={draggable}
      dragHeld={dragHeld}
      suppressClick={suppressClick}
      kinds={kinds}
      selectedTicketId={selectedTicketId}
      emptyLabel={emptyLabel}
      emptyAction={emptyAction}
    />
  );
  if (lane.isPending) {
    content = (
      <Spinner className="m-2 size-4 text-muted-foreground" aria-label={`Loading ${stage.name}`} />
    );
  } else if (lane.isError && lane.data === undefined) {
    content = (
      <div role="alert" className="flex flex-col items-start gap-2 px-1.5 text-sm">
        <span className="text-muted-foreground">Couldn’t load these tickets.</span>
        <Button variant="outline" size="xs" onClick={() => void lane.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  return (
    <LaneShell
      stage={stage}
      countLabel={countLabel}
      onFold={onFold}
      collapsed={collapsed}
      onCollapsedChange={
        onCollapsedChange
          ? (nextCollapsed) => onCollapsedChange(stage.id, nextCollapsed)
          : undefined
      }
      droppable={draggable}
      inTab={inTab}
      scrollKey={scrollPaused ? null : JSON.stringify(["factory-lane", projectId, stage.id])}
      scrollReady={lane.data !== undefined}
      refreshing={refreshing}
      overlayClearance={overlayClearance}
    >
      {(scrollRoot) => (
        <>
          {content}
          <LanePageLoader key={JSON.stringify(laneKey)} query={lane} scrollRoot={scrollRoot} />
        </>
      )}
    </LaneShell>
  );
});

function LanePageLoader({
  query,
  scrollRoot,
}: {
  query: UseInfiniteQueryResult<InfiniteData<LanePage>>;
  scrollRoot: RefObject<HTMLDivElement | null>;
}) {
  // Each user scroll toward the end permits one page, even if the sentinel stays visible.
  const budget = useRef<AutoLoadBudget>({ scope: "lane", count: 0 });
  const [scrollEpoch, setScrollEpoch] = useState(0);
  const [controlFocused, setControlFocused] = useState(false);
  const [continuationFailed, setContinuationFailed] = useState(false);
  const [retryRequested, setRetryRequested] = useState(false);
  // React 18 can rerun the effect before the cleared retry flag commits.
  const retryStarted = useRef(false);
  const [resizeEpoch, setResizeEpoch] = useState(0);
  const [scrollMeasurement, setScrollMeasurement] = useState<{
    data: typeof query.data;
    updatedAt: number;
    canScroll: boolean;
    atBottom: boolean;
  } | null>(null);
  // Measure the new page before the fallback can add its own height to the scroll box.
  const canScroll =
    scrollMeasurement === null ||
    scrollMeasurement.data !== query.data ||
    scrollMeasurement.updatedAt !== query.dataUpdatedAt ||
    scrollMeasurement.canScroll;
  useEffect(() => {
    const root = scrollRoot.current;
    if (root && !query.isFetching) {
      setScrollMeasurement({
        data: query.data,
        updatedAt: query.dataUpdatedAt,
        canScroll: root.scrollHeight > root.clientHeight,
        atBottom: root.scrollTop + root.clientHeight >= root.scrollHeight - 1,
      });
    }
  }, [scrollRoot, query.data, query.dataUpdatedAt, query.isFetching, resizeEpoch]);
  useEffect(() => {
    const root = scrollRoot.current;
    if (!root || typeof ResizeObserver === "undefined") return;
    let previousHeight: number | undefined;
    const observer = new ResizeObserver((entries) => {
      const height = entries[0]?.contentRect.height;
      // A scrollbar can change the width when the fallback becomes visible.
      if (height === undefined || height === previousHeight) return;
      previousHeight = height;
      // Hide the fallback before measuring so its own height cannot create overflow.
      setScrollMeasurement(null);
      setResizeEpoch((value) => value + 1);
    });
    observer.observe(root);
    return () => observer.disconnect();
  }, [scrollRoot]);
  useEffect(() => {
    const root = scrollRoot.current;
    if (!root || !query.hasNextPage) return;
    let frame: number | null = null;
    const measureBottom = () => {
      if (frame !== null) return;
      frame = requestAnimationFrame(() => {
        frame = null;
        const atBottom = root.scrollTop + root.clientHeight >= root.scrollHeight - 1;
        setScrollMeasurement((measurement) =>
          measurement === null || measurement.atBottom === atBottom
            ? measurement
            : { ...measurement, atBottom },
        );
      });
    };
    root.addEventListener("scroll", measureBottom, { passive: true });
    return () => {
      root.removeEventListener("scroll", measureBottom);
      if (frame !== null) cancelAnimationFrame(frame);
    };
  }, [scrollRoot, query.hasNextPage]);
  const fetchNextPage = query.fetchNextPage;
  const fetchMore = useCallback(async () => {
    try {
      const result = await fetchNextPage();
      if (result.isError) setContinuationFailed(true);
      return result;
    } catch (error) {
      setContinuationFailed(true);
      throw error;
    }
  }, [fetchNextPage]);
  const paused = query.isError || continuationFailed;
  const { sentinelRef, load } = useLoadMoreWhenVisible<HTMLDivElement>({
    hasMore: query.hasNextPage,
    isFetching: query.isFetching,
    fetchMore,
    scrollRoot,
    budget,
    limit: 1,
    scopeKey: String(scrollEpoch),
    paused,
  });
  useEffect(() => {
    if (!retryRequested || query.isFetching || retryStarted.current) return;
    retryStarted.current = true;
    setRetryRequested(false);
    budget.current.count = 1;
    setContinuationFailed(false);
    load(false);
  }, [retryRequested, query.isFetching, load]);
  useEffect(() => {
    const root = scrollRoot.current;
    if (!root || !query.hasNextPage || paused) return;
    let previousScrollTop = root.scrollTop;
    let userInputAt: number | null = null;
    const inputEvents = ["wheel", "touchstart", "pointerdown", "keydown"] as const;
    const recordUserInput = () => {
      userInputAt = performance.now();
    };
    const resumeLoading = () => {
      const movedTowardEnd = root.scrollTop > previousScrollTop;
      previousScrollTop = root.scrollTop;
      const followsUserInput = userInputAt !== null && performance.now() - userInputAt < 1000;
      userInputAt = null;
      if (
        !movedTowardEnd ||
        !followsUserInput ||
        query.isFetchingNextPage ||
        budget.current.count === 0
      )
        return;
      budget.current.count = 0;
      setScrollEpoch((value) => value + 1);
    };
    for (const event of inputEvents) {
      root.addEventListener(event, recordUserInput, { passive: true });
    }
    root.addEventListener("scroll", resumeLoading, { passive: true });
    return () => {
      for (const event of inputEvents) root.removeEventListener(event, recordUserInput);
      root.removeEventListener("scroll", resumeLoading);
    };
  }, [scrollRoot, query.hasNextPage, paused, query.isFetchingNextPage]);
  const actionAvailable = query.hasNextPage && !query.isFetching && !paused;
  const atBottom =
    scrollMeasurement?.data === query.data &&
    scrollMeasurement?.updatedAt === query.dataUpdatedAt &&
    scrollMeasurement?.atBottom;
  const visibleFallback = (!canScroll || atBottom) && actionAvailable && budget.current.count > 0;
  return (
    <>
      {paused && query.data !== undefined && (
        <div role="alert" className="px-1.5 text-sm text-muted-foreground">
          {continuationFailed || query.isFetchNextPageError
            ? "Couldn’t load more tickets."
            : "Couldn’t refresh these tickets."}
          <Button
            variant="ghost"
            size="xs"
            onClick={() => {
              if (continuationFailed || query.isFetchNextPageError) {
                retryStarted.current = false;
                setRetryRequested(true);
              } else void query.refetch();
            }}
          >
            Try again
          </Button>
        </div>
      )}
      {query.isFetchingNextPage && (
        <p role="status" className="px-1.5 text-sm text-muted-foreground">
          Loading more tickets…
        </p>
      )}
      {query.hasNextPage && !paused && (
        <div ref={sentinelRef} aria-hidden="true" className="h-px shrink-0" />
      )}
      {(query.hasNextPage || controlFocused) && (
        <button
          type="button"
          className={`${visibleFallback ? "mt-1 underline underline-offset-2 " : "sr-only "}self-start rounded-sm text-sm text-muted-foreground focus-visible:not-sr-only focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring`}
          aria-disabled={!actionAvailable}
          aria-busy={query.isFetching}
          onFocus={() => setControlFocused(true)}
          onBlur={() => setControlFocused(false)}
          onClick={() => {
            if (!actionAvailable) return;
            budget.current.count = 1;
            load(false);
          }}
        >
          {query.hasNextPage ? "Show more tickets" : "All tickets shown"}
        </button>
      )}
    </>
  );
}

/** A neutral empty line that keeps the configured stage's name. */
export function emptyLaneLabel(stage: FactoryStage, initialStageId: string): string {
  return stage.id === initialStageId
    ? "Nothing new right now."
    : `Nothing in ${stage.name} right now.`;
}

function LaneShell({
  stage,
  countLabel,
  onFold,
  collapsed = false,
  onCollapsedChange,
  droppable = false,
  inTab = false,
  scrollKey = null,
  scrollReady = false,
  refreshing = false,
  children,
  overlayClearance,
}: {
  stage: FactoryStage;
  countLabel: string | undefined;
  onFold?: () => void;
  collapsed?: boolean;
  onCollapsedChange?: (collapsed: boolean) => void;
  /** A dragged card can be dropped here, moving it to this stage. */
  droppable?: boolean;
  inTab?: boolean;
  scrollKey?: string | null;
  scrollReady?: boolean;
  /** Its cards, shown from the cache, are refreshing. */
  refreshing?: boolean;
  children: ReactNode | ((scrollRoot: RefObject<HTMLDivElement | null>) => ReactNode);
  overlayClearance?: string;
}) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const onScroll = useScrollRestore(scrollRef, collapsed ? null : scrollKey, scrollReady);
  const drop = useDroppable({
    id: `lane:${stage.id}`,
    data: { stageId: stage.id },
    disabled: !droppable,
  });
  const dropTarget = droppable && drop.isOver;
  if (collapsed) {
    return (
      <section
        ref={drop.setNodeRef}
        aria-label={stage.name}
        data-testid={`factory-lane-${stage.id}`}
        data-collapsed=""
        className={cn(
          "relative flex w-12 shrink-0 flex-col items-center py-2",
          LANE_DIVIDER_CLASS,
          dropTarget && "ring-2 ring-primary",
        )}
      >
        <Button
          variant="ghost"
          data-lane-toggle={stage.id}
          aria-label={
            countLabel === undefined
              ? `Expand ${stage.name}`
              : `Expand ${stage.name}, ${countLabel}`
          }
          title={`Expand ${stage.name}`}
          className="h-auto flex-col gap-2 px-1 py-2 text-sm font-medium text-muted-foreground"
          onClick={() => onCollapsedChange?.(false)}
        >
          <ChevronsRightIcon aria-hidden />
          <StageIcon stage={stage} />
          <span className="[writing-mode:vertical-rl]">{stage.name}</span>
          {countLabel !== undefined && <span className="tabular-nums">{countLabel}</span>}
        </Button>
        {/* A collapsed first end lane keeps the control that folds Finished away. */}
        {onFold && (
          <Button
            variant="ghost"
            size="icon-xs"
            data-fold-finished=""
            aria-label="Fold finished stages"
            title="Fold finished stages"
            onClick={onFold}
          >
            <ChevronsRightLeftIcon aria-hidden />
          </Button>
        )}
      </section>
    );
  }
  return (
    <section
      ref={drop.setNodeRef}
      aria-label={inTab ? undefined : stage.name}
      data-testid={`factory-lane-${stage.id}`}
      className={cn(
        inTab
          ? "flex min-h-0 flex-1 flex-col px-4 pt-3"
          : "relative flex max-w-[calc(440px+1rem)] min-w-52 flex-1 basis-0 flex-col px-2 pt-3",
        !inTab && LANE_DIVIDER_CLASS,
        dropTarget && "ring-2 ring-primary",
      )}
    >
      {!inTab && (
        <div className="flex h-6 shrink-0 items-center gap-1 mb-3">
          <h2 className="flex min-w-0 flex-1 items-center justify-between gap-2 text-sm font-medium text-muted-foreground">
            <StageBadge stage={stage} showInstructions className="h-6 rounded-md px-2.5" />
            <span className="flex items-center gap-1.5 tabular-nums">
              {refreshing && <Spinner className="size-3" aria-label={`Refreshing ${stage.name}`} />}
              {countLabel}
            </span>
          </h2>
          {onFold && (
            <Button
              variant="ghost"
              size="icon-xs"
              className="size-6"
              data-fold-finished=""
              aria-label="Fold finished stages"
              title="Fold finished stages"
              onClick={onFold}
            >
              <ChevronsRightLeftIcon aria-hidden />
            </Button>
          )}
          {onCollapsedChange && (
            <Button
              variant="ghost"
              size="icon-xs"
              className="size-6"
              data-lane-toggle={stage.id}
              aria-label={`Collapse ${stage.name}`}
              title={`Collapse ${stage.name}`}
              onClick={() => onCollapsedChange(true)}
            >
              <ChevronsLeftIcon aria-hidden />
            </Button>
          )}
        </div>
      )}
      <div
        ref={scrollRef}
        onScroll={onScroll}
        className="-mx-2 flex min-h-0 flex-1 flex-col overflow-y-auto px-2 pt-0.5 pb-2"
        style={{ paddingBottom: overlayClearance }}
      >
        {inTab && refreshing && (
          <Spinner
            className="mx-auto mb-2 size-3 shrink-0 text-muted-foreground"
            aria-label={`Refreshing ${stage.name}`}
          />
        )}
        {typeof children === "function" ? children(scrollRef) : children}
      </div>
    </section>
  );
}
