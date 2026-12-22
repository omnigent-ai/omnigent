import {
  BellIcon,
  BellOffIcon,
  BrainIcon,
  ClockIcon,
  Columns3Icon,
  FolderIcon,
  HouseIcon,
  MessageCirclePlusIcon,
  MessageCircleIcon,
  MoreHorizontalIcon,
  PencilIcon,
  PlugIcon,
  RefreshCwIcon,
  ScrollTextIcon,
  SearchIcon,
  Settings2Icon,
  ShareIcon,
  Trash2Icon,
  UsersIcon,
  XIcon,
} from "lucide-react";
import { useCallback, useLayoutEffect, useRef, useState, useSyncExternalStore } from "react";
import { create } from "zustand";
import { ProjectLandingIcon } from "@/components/ProjectIconPicker";
import { useProjectHomePaletteCommands } from "@/projectHome/useProjectHomePaletteCommands";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Spinner } from "@/components/ui/spinner";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  PROJECT_HEADER_RENAME_KEY,
  useProjectConfig,
  useProjectRenames,
  useProjects,
  useProjectNameResolution,
  useRenameProject,
} from "@/hooks/useConversations";
import { ProjectMembersNotMovedError } from "@/lib/projectsApi";
import { isSupersededWrite } from "@/lib/supersededWrite";
import { showToast } from "@/components/ui/toast";
import { InlineRenameInput } from "@/shell/InlineRenameInput";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { ENABLED_COMPOSER_INPUT_SELECTOR } from "@/components/composer/engine/composerInput";
import { useLocation, useNavigate, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { canManageShares, type FactoryStage } from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import { MobileHeaderButton } from "@/shell/MobileHeaderButton";
import { MOBILE_GLASS_SURFACE } from "@/shell/mobileGlass";
import { SessionMenuHeader } from "@/shell/SessionMenuHeader";
import { useProjectFolderMenu } from "@/shell/Sidebar";
import {
  PROJECT_ACTIONS_TRIGGER_ATTRIBUTE,
  PROJECT_ID_PARAM,
  PROJECT_PANEL_SESSION_PARAM,
  projectHomePath,
  projectNameFromHomePath,
  projectToolSearch,
} from "./projectHomeNavigation";
import { useFactoryFeature, useFactoryProject } from "./useFactoryProject";
import { FactoryNewTicketTrigger, FactoryProjectActions } from "./FactoryProjectActions";
import { FactoryPhoneSearch } from "./FactoryPhoneSearch";
import { FactoryMandateDialog } from "./FactoryMandateDialog";
import { FactoryHomeSpaceDialog } from "./FactoryHomeSpaceDialog";
import { FactoryShareDialog } from "./FactoryShareDialog";
import { FactoryStagesDialog } from "./FactoryStagesDialog";
import { FactoryProjectSpend } from "./FactoryProjectSpend";
import { FactoryConnectionsMenu, useFactoryConnectionsAvailable } from "./FactoryConnectionsMenu";
import { reviewerEmptyStateText, teamAccess } from "./FactoryTeamDialog";
import { useReviewerSetupNeeded } from "./FactoryReviewerStatus";
import { AttentionCount, AttentionDot } from "./FactoryAttentionBadges";
import { ProjectLeadButton, useProjectLeadToggle } from "./ProjectLeadButton";
import { useSpacesEnabled } from "@/spaces/ui/spaceQueries";
import { useUnavailableProjectTools } from "./FactoryProjectAutomations";
import { pendingProposalsLabel, usePendingMandateProposals } from "./usePendingMandateProposals";

interface ProjectComposerState {
  open: boolean;
  setOpen: (open: boolean) => void;
}

/** Whether the project home's floating composer shows; the header button and the page share it. */
export const useProjectComposerStore = create<ProjectComposerState>((set) => ({
  open: false,
  setOpen: (open) => set({ open }),
}));

function useOpenProjectComposer(projectName: string, canCreateSession: boolean) {
  const isMobile = useIsMobileViewport();
  const navigate = useNavigate();
  const setOpen = useProjectComposerStore((state) => state.setOpen);
  const allowed = useRef(canCreateSession);
  allowed.current = canCreateSession;
  return useCallback(() => {
    if (!allowed.current) return;
    if (isMobile) void navigate(`/?project=${encodeURIComponent(projectName)}`);
    else setOpen(true);
  }, [isMobile, navigate, projectName, setOpen]);
}

interface ProjectBoardSearchState {
  query: string;
  setQuery: (query: string) => void;
}

/** The project's search controls and board share the same ticket or session filter. */
export const useProjectBoardSearchStore = create<ProjectBoardSearchState>((set) => ({
  query: "",
  setQuery: (query) => set({ query }),
}));

export function useProjectHomeConfig(projectName: string, enabled = true) {
  const {
    data: projects,
    isLoading: projectsLoading,
    isSuccess: projectsLoaded,
    isFetching: projectsFetching,
    isError: projectsFailed,
    isStale: projectsStale,
  } = useProjects({
    enabled,
    subscribed: enabled,
  });
  const [searchParams] = useSearchParams();
  const requestedId = searchParams.get(PROJECT_ID_PARAM);
  const namedProject = useProjectNameResolution(projectName, projects);
  const project = enabled
    ? requestedId
      ? projects?.find((candidate) => candidate.id === requestedId)
      : namedProject
    : undefined;
  const projectId = project?.id ?? null;
  const { data: config } = useProjectConfig(projectId);
  return {
    projects,
    projectsFetching,
    projectsFailed,
    projectsStale,
    projectId,
    projectName: project?.name ?? projectName,
    config,
    projectsLoading,
    projectsLoaded,
  };
}

/** The project icon and name, with the desktop actions kept mounted beside them. */
export function ProjectHomeTitle({ projectName: routeName }: { projectName: string }) {
  const isMobile = useIsMobileViewport();
  const {
    projects,
    projectsFetching,
    projectsFailed,
    projectsStale,
    projectId,
    projectName,
    config,
    projectsLoading,
    projectsLoaded,
  } = useProjectHomeConfig(routeName);
  const renames = useProjectRenames();
  const [searchParams] = useSearchParams();
  const factoryFeature = useFactoryFeature();
  const serverInfo = useServerInfo();
  const { owner, projectId: factoryProjectId, betaAvailable } = useFactoryProject(projectName);
  const location = useLocation();
  const navigate = useNavigate();
  const restoreTitleFocus = useRef(false);
  const rename = useRenameProject({
    mutationKey: PROJECT_HEADER_RENAME_KEY,
  });
  const currentProjectId = searchParams.get(PROJECT_ID_PARAM) ?? projectId;
  const projectRenames = renames.filter((operation) => {
    const target = operation.target;
    if (!target) return false;
    if (
      operation.status === "error" &&
      !(operation.error instanceof ProjectMembersNotMovedError) &&
      projectName !== target.oldName
    )
      return false;
    if (currentProjectId !== null && operation.projectId !== null)
      return currentProjectId === operation.projectId;
    return (
      projectName === target.oldName ||
      ((operation.status === "success" || operation.error instanceof ProjectMembersNotMovedError) &&
        projectName === target.newName)
    );
  });
  const latestRename = projectRenames.at(-1);
  const [, setReconciliationVersion] = useState(0);
  const renaming = projectRenames.some(
    (operation) =>
      operation.status === "pending" ||
      ((operation.status === "success" || operation.error instanceof ProjectMembersNotMovedError) &&
        !operation.navigationHandled.current),
  );
  const renameError = latestRename?.status === "error" ? latestRename.error : null;
  const savedRename =
    latestRename?.status === "success" ||
    latestRename?.error instanceof ProjectMembersNotMovedError;
  useLayoutEffect(() => {
    const target = latestRename?.target;
    const requestedId = searchParams.get(PROJECT_ID_PARAM);
    const currentName = projects?.find((project) => project.id === latestRename?.projectId)?.name;
    const savedNameInCache = currentName === target?.newName;
    if (
      !savedRename ||
      !target ||
      latestRename.navigationHandled.current ||
      (latestRename.status === "success" &&
        currentName === target.oldName &&
        (projectsFailed || projectsStale)) ||
      (latestRename.error instanceof ProjectMembersNotMovedError && projectsFetching) ||
      (!savedNameInCache && ((!projectsLoaded && !projectsFailed) || projectsFetching))
    )
      return;
    latestRename.navigationHandled.current = true;
    // Refresh the title after consuming the outcome, even when no navigation is needed.
    setReconciliationVersion((version) => version + 1);
    const currentRouteName = projectNameFromHomePath(location.pathname);
    if (
      currentRouteName !== target.oldName ||
      (requestedId !== null && requestedId !== latestRename.projectId)
    )
      return;
    if (!currentName || currentName === target.oldName) return;
    void navigate(
      { pathname: projectHomePath(currentName), search: location.search },
      { replace: true },
    );
  }, [
    latestRename,
    savedRename,
    projects,
    projectsLoaded,
    projectsFetching,
    projectsFailed,
    projectsStale,
    searchParams,
    location.pathname,
    location.search,
    navigate,
  ]);
  const renameProject = async (oldName: string, newName: string) => {
    if (
      factoryProjectId === null ||
      (!projectsLoaded && !projectsFailed) ||
      renaming ||
      currentProjectId === null
    )
      return false;
    const id = currentProjectId;
    try {
      await rename.mutateAsync({ id, oldName, newName });
      return true;
    } catch (error) {
      if (error instanceof ProjectMembersNotMovedError) {
        showToast(error.message);
        return true;
      }
      return false;
    }
  };
  const canEditIcon =
    (serverInfo !== "loading" && !factoryFeature && !searchParams.has(PROJECT_ID_PARAM)) || owner;
  if (isMobile) return <h1 className="sr-only">{projectName}</h1>;
  return (
    <div
      data-factory-project-title={factoryProjectId !== null ? "" : undefined}
      className={cn("flex min-w-0 items-center gap-3", factoryProjectId !== null && "flex-1")}
    >
      <ProjectLandingIcon
        projectId={projectId}
        projectName={projectName}
        config={config}
        // The PATCH replaces the whole config, so editing waits until it loads.
        // A label-only folder (`projectId === null`) has no config to lose.
        configReady={
          canEditIcon && !projectsLoading && (projectId === null || config !== undefined)
        }
        small
      />
      <ProjectHomeName
        key={`${projectId}:${projectName}`}
        projectName={projectName}
        canRename={
          factoryProjectId !== null &&
          canEditIcon &&
          (projectsLoaded || projectsFailed) &&
          currentProjectId !== null
        }
        renaming={renaming}
        renameError={renameError}
        draftName={
          latestRename?.status === "error"
            ? (latestRename.target?.newName ?? projectName)
            : projectName
        }
        onRename={renameProject}
        restoreFocus={restoreTitleFocus}
        factory={factoryProjectId !== null}
      />
      <div
        className={cn(
          "flex items-center gap-2",
          factoryProjectId !== null ? "ml-auto min-w-0 pl-3" : "shrink-0",
        )}
      >
        {factoryProjectId !== null && betaAvailable && (
          <FactoryProjectSpend projectId={factoryProjectId} />
        )}
        <ProjectHomeActions projectName={projectName} />
      </div>
    </div>
  );
}

function ProjectHomeName({
  projectName,
  canRename,
  renaming,
  renameError,
  draftName,
  onRename,
  restoreFocus,
  factory,
}: {
  projectName: string;
  canRename: boolean;
  renaming: boolean;
  renameError: Error | null;
  draftName: string;
  onRename: (oldName: string, newName: string) => Promise<boolean>;
  restoreFocus: { current: boolean };
  /** A Factory board's title keeps a readable width beside its header actions. */
  factory: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [savedName, setSavedName] = useState(projectName);
  const titleButton = useRef<HTMLButtonElement>(null);
  useLayoutEffect(() => {
    if (!restoreFocus.current || editing || renaming || !titleButton.current) return;
    restoreFocus.current = false;
    if (document.activeElement === document.body) titleButton.current.focus();
  });
  const commit = async (value: string) => {
    setEditing(false);
    const newName = value.trim();
    if (!canRename || !newName || newName === savedName || renaming) return;
    if (await onRename(savedName, newName)) setSavedName(newName);
  };
  return (
    <div className={cn("flex-1", factory ? "min-w-24" : "min-w-0")}>
      <h1 title={savedName} className="min-w-0 truncate text-xl font-medium text-foreground">
        {canRename && editing ? (
          <InlineRenameInput
            initialValue={draftName}
            ariaLabel="Project name"
            onCommit={(value, via) => {
              restoreFocus.current = via === "enter";
              void commit(value);
            }}
            onCancel={() => {
              restoreFocus.current = true;
              setEditing(false);
            }}
            className="w-full min-w-0 rounded-sm bg-transparent outline-none focus-visible:ring-1 focus-visible:ring-ring/60"
          />
        ) : canRename ? (
          <button
            ref={(button) => {
              if (button === null && document.activeElement === titleButton.current)
                restoreFocus.current = true;
              titleButton.current = button;
            }}
            type="button"
            disabled={renaming}
            onClick={() => {
              setEditing(true);
            }}
            className="max-w-full cursor-pointer truncate rounded text-left hover:underline focus-visible:underline focus-visible:outline-none"
          >
            {savedName}
          </button>
        ) : (
          savedName
        )}
      </h1>
      {renameError &&
        !isSupersededWrite(renameError) &&
        !(renameError instanceof ProjectMembersNotMovedError) && (
          <p className="text-ui text-destructive" role="alert">
            {renameError.message}
          </p>
        )}
    </div>
  );
}

// The shell gives wide mobile layouts room for controls starting at 600px.
const PHONE_HEADER_QUERY = "(max-width: 599.98px)";
function subscribePhoneHeader(callback: () => void) {
  if (typeof window === "undefined" || !window.matchMedia) return () => {};
  const query = window.matchMedia(PHONE_HEADER_QUERY);
  query.addEventListener("change", callback);
  return () => query.removeEventListener("change", callback);
}
function isPhoneHeaderWidth() {
  if (typeof window === "undefined" || !window.matchMedia) return false;
  return window.matchMedia(PHONE_HEADER_QUERY).matches;
}
function usePhoneHeader() {
  const isMobile = useIsMobileViewport();
  const narrow = useSyncExternalStore(subscribePhoneHeader, isPhoneHeaderWidth, () => false);
  return isMobile && narrow;
}

/** The header's right-hand actions; phones add the project actions as the session page's icon buttons. */
export function ProjectHomeHeaderActions({ projectName }: { projectName: string }) {
  const isMobile = useIsMobileViewport();
  const isPhone = usePhoneHeader();
  const {
    projectId,
    pending,
    error,
    canEdit,
    canCreateSession,
    owner,
    betaAvailable,
    initialStage,
  } = useFactoryProject(projectName);
  const [searchParams] = useSearchParams();
  const boardOpen = !searchParams.has("tab");
  let searchLabel = projectId !== null ? "Search tickets" : "Filter sessions";
  if (pending || error) searchLabel = "Search project";
  let createAction = null;
  if (projectId !== null && !isMobile && canEdit) {
    createAction = (
      <FactoryHeaderBoardActions
        key={projectId}
        projectId={projectId}
        canEdit={canEdit}
        boardOpen={boardOpen}
      />
    );
  } else if (projectId !== null && canEdit && !isPhone) {
    createAction = (
      <FactoryProjectActions
        key={projectId}
        projectId={projectId}
        compact={isMobile}
        onNewTicket={() => useProjectComposerStore.getState().setOpen(false)}
      />
    );
  } else if (canCreateSession && !(projectId !== null && isPhone)) {
    createAction = (
      <ProjectNewSessionButton projectName={projectName} canCreateSession={canCreateSession} />
    );
  }
  return (
    <div className="contents" data-factory-project-header={projectId !== null ? "" : undefined}>
      {projectId === null && <ProjectBoardSearch label={searchLabel} />}
      {projectId !== null && (
        <>
          {/* Phones keep their compact Lead control. */}
          {boardOpen && isMobile && (
            <ProjectLeadButton
              projectId={projectId}
              plain={isPhone}
              onOpen={() => useProjectComposerStore.getState().setOpen(false)}
            />
          )}
          {!isPhone && (
            <FactoryHeaderConnections
              key={`connections-${projectId}`}
              projectId={projectId}
              projectName={projectName}
              owner={owner}
              betaAvailable={betaAvailable === true}
              initialStage={initialStage}
              compact={isMobile}
            />
          )}
        </>
      )}
      {createAction}
      {isMobile && <ProjectHomeActions projectName={projectName} />}
    </div>
  );
}

function FactoryHeaderBoardActions({
  projectId,
  canEdit,
  boardOpen,
}: {
  projectId: string;
  canEdit: boolean;
  boardOpen: boolean;
}) {
  const closeComposer = () => useProjectComposerStore.getState().setOpen(false);
  const { lead, sessionId, open, toggle } = useProjectLeadToggle(projectId, {
    enabled: boardOpen,
    onOpen: closeComposer,
  });
  const hasLead = canEdit && boardOpen && lead !== null && Boolean(sessionId);
  return (
    <>
      {hasLead && (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              size="sm"
              aria-expanded={open}
              aria-controls={open ? "project-session-panel" : undefined}
              className="w-7 min-w-0 px-0 xl:w-auto xl:max-w-56 xl:px-2.5"
              aria-label={`Chat with ${lead.name}`}
              onClick={() => {
                if (open) {
                  closeComposer();
                  const panel = document.querySelector("[data-project-session-panel]");
                  const target =
                    panel
                      ?.querySelector("[data-composer-input-area]")
                      ?.querySelector<HTMLElement>(ENABLED_COMPOSER_INPUT_SELECTOR) ??
                    panel?.querySelector<HTMLButtonElement>("button");
                  target?.focus();
                } else void toggle();
              }}
            >
              <MessageCircleIcon />{" "}
              <span className="hidden truncate xl:block">Chat with {lead.name}</span>
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom" className="xl:hidden">
            Chat with {lead.name}
          </TooltipContent>
        </Tooltip>
      )}
      {canEdit && (
        <FactoryProjectActions
          projectId={projectId}
          onNewTicket={closeComposer}
          secondary={hasLead}
        />
      )}
    </>
  );
}

function FactoryHeaderConnections({
  projectId,
  projectName,
  owner,
  betaAvailable,
  initialStage,
  compact,
}: {
  projectId: string;
  projectName: string;
  owner: boolean;
  betaAvailable: boolean;
  initialStage: FactoryStage | undefined;
  compact: boolean;
}) {
  return (
    <FactoryConnectionsMenu
      projectId={projectId}
      projectName={projectName}
      owner={owner}
      initialStage={initialStage}
      slackAvailable={betaAvailable}
      compact={compact}
    />
  );
}

/**
 * Project settings, plus an overflow menu to rename or delete the project. A Factory
 * project someone shared with the caller isn't theirs to change, so those stay
 * hidden; the flag check comes first so no Factory query runs while it's off.
 */
function ProjectHomeActions({ projectName }: { projectName: string }) {
  const factoryFeature = useFactoryFeature();
  const serverInfo = useServerInfo();
  const [searchParams] = useSearchParams();
  return serverInfo === "loading" || factoryFeature || searchParams.has(PROJECT_ID_PARAM) ? (
    <FactoryProjectHomeActions projectName={projectName} />
  ) : (
    <ProjectHomeActionsMenu projectName={projectName} ownerActions />
  );
}

function FactoryProjectHomeActions({ projectName }: { projectName: string }) {
  const { owner, pending, error, retry } = useFactoryProject(projectName);
  return (
    <>
      {!owner && pending && (
        <Spinner aria-label="Checking project access" className="shrink-0 text-muted-foreground" />
      )}
      {!owner && !pending && error && (
        <Tooltip>
          <TooltipTrigger asChild>
            <MobileHeaderButton
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label="Retry project access"
              className="text-muted-foreground"
              onClick={retry}
            >
              <RefreshCwIcon />
            </MobileHeaderButton>
          </TooltipTrigger>
          <TooltipContent>Project access unavailable. Retry.</TooltipContent>
        </Tooltip>
      )}
      <ProjectHomeActionsMenu projectName={projectName} ownerActions={owner} />
    </>
  );
}

/** :param ownerActions: Whether to offer project settings, rename and delete. */
function ProjectHomeActionsMenu({
  projectName: routeName,
  ownerActions,
}: {
  projectName: string;
  ownerActions: boolean;
}) {
  const isMobile = useIsMobileViewport();
  const isPhone = usePhoneHeader();
  const navigate = useNavigate();
  const { projectId, projectName, config } = useProjectHomeConfig(routeName);
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  const { actions, dialogs } = useProjectFolderMenu(
    projectName,
    projectId,
    config?.icon,
    (_oldName, newName) =>
      navigate(
        { pathname: projectHomePath(newName), search: `?${searchParams}` },
        { replace: true },
      ),
    () => navigate("/", { replace: true }),
  );
  const factory = useFactoryProject(projectName);
  const phoneFactory = isPhone && factory.projectId !== null;
  const { available: connectionsAvailable } = useFactoryConnectionsAvailable(
    factory.owner,
    factory.betaAvailable,
  );
  const connectionsPanelProjectId = phoneFactory ? factory.projectId : null;
  const [connectionsProjectId, setConnectionsProjectId] = useState<string | null>(null);
  if (connectionsProjectId !== null && connectionsProjectId !== connectionsPanelProjectId)
    setConnectionsProjectId(null);
  const menuTrigger = useRef<HTMLButtonElement>(null);
  const spacesEnabled = useSpacesEnabled();
  const unavailableTools = useUnavailableProjectTools();
  // Phones have no tool rail, so the header and menu carry the Team tab's mark.
  const teamNeeds = useReviewerSetupNeeded(
    isMobile ? factory.projectId : null,
    factory.owner,
    factory.reviewWorkflow,
  )
    ? reviewerEmptyStateText(true)
    : null;
  const { canCreateSession } = factory;
  const stagesProjectId = factory.canEdit ? factory.projectId : null;
  const homeSpaceProjectId =
    ownerActions &&
    factory.betaAvailable === true &&
    factory.homeSpaceSupported === true &&
    spacesEnabled
      ? factory.projectId
      : null;
  // Everyone who reads a Factory project reads its mandate; Managers and the owner change it.
  const mandateProjectId = factory.projectId;
  const canEditMandate =
    factory.permissionLevel !== null &&
    teamAccess(factory.owner, factory.permissionLevel).canManage;
  const pendingProposals = usePendingMandateProposals(
    mandateProjectId,
    canEditMandate,
    factory.betaAvailable === true,
  );
  const menuMarked = !isMobile && pendingProposals > 0;
  // The project each dialog opened for; losing access to it, or another project,
  // closes the dialog for good rather than until the access comes back.
  const [editingStages, setEditingStages] = useState<string | null>(null);
  if (editingStages !== null && editingStages !== stagesProjectId) setEditingStages(null);
  const [editingHomeSpace, setEditingHomeSpace] = useState<string | null>(null);
  if (editingHomeSpace !== null && editingHomeSpace !== homeSpaceProjectId)
    setEditingHomeSpace(null);
  const [editingMandate, setEditingMandate] = useState<string | null>(null);
  if (editingMandate !== null && editingMandate !== mandateProjectId) setEditingMandate(null);
  // Only a Manager, the owner included, sees or changes who the project is shared with.
  const shareProjectId =
    factory.permissionLevel !== null && canManageShares(factory.permissionLevel)
      ? factory.projectId
      : null;
  const [sharing, setSharing] = useState<string | null>(null);
  if (sharing !== null && sharing !== shareProjectId) setSharing(null);
  // Set as the menu closes, so its focus return doesn't pull focus out of the dialog.
  const opening = useRef<
    "stages" | "mandate" | "share" | "homeSpace" | "tool" | "connections" | null
  >(null);
  function openTeam() {
    opening.current = "tool";
    replaceSearchParams(projectToolSearch(searchParams, "team"));
  }
  function openMandate() {
    setEditingMandate(mandateProjectId);
  }
  const openComposer = useOpenProjectComposer(projectName, canCreateSession);
  useProjectHomePaletteCommands(
    projectName,
    ownerActions ? actions : null,
    canCreateSession ? openComposer : null,
  );
  const buttonClass = cn("text-muted-foreground", isMobile && "mobile-touch-target");
  const attentionIconClass =
    "flex size-8 items-center justify-center rounded-full bg-primary/15 text-primary group-hover/button:bg-primary/20 group-active/button:bg-primary/20";
  const iconClass = isMobile ? "size-5" : undefined;
  const itemClass = cn("mobile-touch-target", isMobile && "gap-2.5 px-2.5 py-2");
  // A shared project's members still read its mandate, and its Editors edit its stages;
  // the rest is the owner's.
  if (!ownerActions && mandateProjectId === null) return null;
  return (
    <div className={isMobile ? "contents" : "flex shrink-0 items-center gap-0.5"}>
      {ownerActions && !phoneFactory && (
        <Tooltip>
          <TooltipTrigger asChild>
            <MobileHeaderButton
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label="Project settings"
              data-testid="project-home-settings"
              className={buttonClass}
              onClick={actions.openSettings}
            >
              <Settings2Icon className={iconClass} />
            </MobileHeaderButton>
          </TooltipTrigger>
          <TooltipContent side="bottom">Project settings</TooltipContent>
        </Tooltip>
      )}
      {isMobile && teamNeeds && (
        <MobileHeaderButton
          glass={!phoneFactory}
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={`Team: ${teamNeeds}`}
          className={buttonClass}
          onClick={openTeam}
        >
          <span className={attentionIconClass}>
            <UsersIcon className={iconClass} />
          </span>
        </MobileHeaderButton>
      )}
      {isMobile && pendingProposals > 0 && (
        <MobileHeaderButton
          glass={!phoneFactory}
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={`Mandate${pendingProposalsLabel(pendingProposals)}`}
          className={buttonClass}
          onClick={openMandate}
        >
          <span className={attentionIconClass}>
            <ScrollTextIcon className={iconClass} />
          </span>
        </MobileHeaderButton>
      )}
      {/* Non-modal on phones, as in the session header: a modal menu leaves itself the only touch target. */}
      <DropdownMenu
        modal={!isMobile}
        onOpenChange={(open) => {
          if (open) {
            opening.current = null;
            actions.onMenuOpen();
          } else {
            actions.onMenuClose();
          }
        }}
      >
        <DropdownMenuTrigger asChild>
          <MobileHeaderButton
            ref={menuTrigger}
            glass={!phoneFactory}
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label={`Project actions for ${projectName}${
              menuMarked ? pendingProposalsLabel(pendingProposals) : ""
            }`}
            data-testid="project-home-actions"
            {...{ [PROJECT_ACTIONS_TRIGGER_ATTRIBUTE]: "" }}
            className={cn(buttonClass, menuMarked && "relative")}
          >
            <MoreHorizontalIcon className={iconClass} />
            {menuMarked && <AttentionDot corner />}
          </MobileHeaderButton>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align={isMobile ? "end" : "start"}
          collisionPadding={isMobile ? 16 : undefined}
          className={cn(
            "min-w-40",
            MOBILE_GLASS_SURFACE,
            isMobile && "w-[calc(100vw-2rem)] max-w-[calc(100vw-2rem)]",
          )}
          onCloseAutoFocus={(event) => {
            const dialog = opening.current;
            if (dialog === null) {
              actions.onCloseAutoFocus(event);
              return;
            }
            event.preventDefault();
            opening.current = null;
            // An opened tool keeps the focus it took rather than returning it here.
            if (dialog === "tool") return;
            if (dialog === "connections") setConnectionsProjectId(connectionsPanelProjectId);
            else if (dialog === "stages") setEditingStages(stagesProjectId);
            else if (dialog === "homeSpace") setEditingHomeSpace(homeSpaceProjectId);
            else if (dialog === "mandate") openMandate();
            else setSharing(shareProjectId);
          }}
        >
          {isMobile && <SessionMenuHeader title={projectName} />}
          {phoneFactory && (
            <>
              {connectionsAvailable && (
                <DropdownMenuItem
                  className={itemClass}
                  onSelect={() => {
                    opening.current = "connections";
                  }}
                >
                  <PlugIcon className="size-4" /> Connections
                </DropdownMenuItem>
              )}
              {factory.canEdit && (
                <FactoryNewTicketTrigger
                  menuItemClassName={itemClass}
                  focusReturnRef={menuTrigger}
                  onOpen={() => {
                    useProjectComposerStore.getState().setOpen(false);
                    opening.current = "tool";
                  }}
                />
              )}
              {!factory.canEdit && canCreateSession && (
                <DropdownMenuItem className={itemClass} onSelect={openComposer}>
                  <MessageCirclePlusIcon /> New session
                </DropdownMenuItem>
              )}
              {ownerActions && (
                <DropdownMenuItem className={itemClass} onSelect={actions.openSettings}>
                  <Settings2Icon className="size-5" /> Project settings
                </DropdownMenuItem>
              )}
            </>
          )}
          {/* Phones have no tool rail, so the menu opens the project's tools full-screen. */}
          {isMobile && factory.projectId !== null && (
            <>
              <DropdownMenuItem
                className={itemClass}
                onSelect={() => {
                  // Files hides behind the composer, as it does behind a ticket.
                  useProjectComposerStore.getState().setOpen(false);
                  opening.current = "tool";
                  replaceSearchParams(projectToolSearch(searchParams, "files"));
                }}
              >
                <FolderIcon className="size-3.5" />
                Files
              </DropdownMenuItem>
              <DropdownMenuItem className={itemClass} onSelect={openTeam}>
                <UsersIcon className="size-3.5" />
                Team
                {teamNeeds && (
                  <>
                    <span className="sr-only">: {teamNeeds}</span>
                    <AttentionDot className="ml-auto" />
                  </>
                )}
              </DropdownMenuItem>
              {factory.betaAvailable === true && (
                <DropdownMenuItem
                  className={itemClass}
                  onSelect={() => {
                    opening.current = "tool";
                    replaceSearchParams(projectToolSearch(searchParams, "memory"));
                  }}
                >
                  <BrainIcon className="size-3.5" />
                  Memory
                </DropdownMenuItem>
              )}
              {!unavailableTools.has("automations") && (
                <DropdownMenuItem
                  className={itemClass}
                  onSelect={() => {
                    opening.current = "tool";
                    replaceSearchParams(projectToolSearch(searchParams, "automations"));
                  }}
                >
                  <ClockIcon className="size-3.5" />
                  Automations
                </DropdownMenuItem>
              )}
            </>
          )}
          {ownerActions && (
            <DropdownMenuItem className={itemClass} onSelect={actions.openRename}>
              <PencilIcon className="size-3.5" />
              Rename project
            </DropdownMenuItem>
          )}
          {stagesProjectId !== null && (
            <DropdownMenuItem
              className={itemClass}
              onSelect={() => {
                opening.current = "stages";
              }}
            >
              <Columns3Icon className="size-3.5" />
              Edit stages
            </DropdownMenuItem>
          )}
          {homeSpaceProjectId !== null && (
            <DropdownMenuItem
              className={itemClass}
              data-testid="project-home-space"
              onSelect={() => {
                opening.current = "homeSpace";
              }}
            >
              <HouseIcon className="size-3.5" />
              Home space
            </DropdownMenuItem>
          )}
          {mandateProjectId !== null && (
            <DropdownMenuItem
              className={itemClass}
              data-testid="project-edit-mandate"
              onSelect={() => {
                opening.current = "mandate";
              }}
            >
              <ScrollTextIcon className="size-3.5" />
              {canEditMandate ? "Edit mandate" : "View mandate"}
              <AttentionCount
                count={pendingProposals}
                label={pendingProposalsLabel(pendingProposals)}
                className="ml-auto"
              />
            </DropdownMenuItem>
          )}
          {shareProjectId !== null && (
            <DropdownMenuItem
              className={itemClass}
              data-testid="project-share"
              onSelect={() => {
                opening.current = "share";
              }}
            >
              <ShareIcon className="size-3.5" />
              Share
            </DropdownMenuItem>
          )}
          {ownerActions && actions.mute && (
            <DropdownMenuItem
              className={itemClass}
              data-testid="mute-project"
              disabled={actions.mute.disabled}
              onSelect={actions.mute.toggle}
            >
              {actions.mute.muted ? (
                <BellIcon className="size-3.5" />
              ) : (
                <BellOffIcon className="size-3.5" />
              )}
              {actions.mute.muted ? "Unmute project" : "Mute project"}
            </DropdownMenuItem>
          )}
          {ownerActions && (
            <>
              <DropdownMenuSeparator />
              <DropdownMenuItem
                className={itemClass}
                variant="destructive"
                onSelect={actions.openDelete}
              >
                <Trash2Icon className="size-3.5" />
                Delete project
              </DropdownMenuItem>
            </>
          )}
        </DropdownMenuContent>
      </DropdownMenu>
      {phoneFactory && factory.projectId !== null && (
        <FactoryConnectionsMenu
          key={factory.projectId}
          projectId={factory.projectId}
          projectName={projectName}
          owner={factory.owner}
          initialStage={factory.initialStage}
          slackAvailable={factory.betaAvailable}
          panel={{
            open: connectionsProjectId === factory.projectId,
            onOpenChange: (open) => setConnectionsProjectId(open ? factory.projectId : null),
            onCloseAutoFocus: (event) => {
              event.preventDefault();
              menuTrigger.current?.focus();
            },
          }}
        />
      )}
      {dialogs}
      {editingStages !== null && editingStages === stagesProjectId && (
        <FactoryStagesDialog
          projectId={editingStages}
          owner={factory.owner}
          onClose={() => setEditingStages(null)}
        />
      )}
      {editingHomeSpace !== null && editingHomeSpace === homeSpaceProjectId && (
        <FactoryHomeSpaceDialog
          projectId={editingHomeSpace}
          projectName={projectName}
          onClose={() => setEditingHomeSpace(null)}
          onSaved={(spaceId) => {
            const next = new URLSearchParams(searchParams);
            if (spaceId !== null) {
              next.set("tab", "home");
              next.delete(PROJECT_PANEL_SESSION_PARAM);
            } else if (next.get("tab") === "home") next.delete("tab");
            replaceSearchParams(next);
          }}
        />
      )}
      {editingMandate !== null && editingMandate === mandateProjectId && (
        <FactoryMandateDialog
          projectId={editingMandate}
          projectName={projectName}
          owner={factory.owner}
          onClose={() => setEditingMandate(null)}
        />
      )}
      {sharing !== null && sharing === shareProjectId && (
        <FactoryShareDialog
          projectId={sharing}
          projectName={projectName}
          owner={factory.owner}
          onClose={() => setSharing(null)}
        />
      )}
    </div>
  );
}

/** Searching a Factory project returns from Home or Rules to its ticket results. */
export function useProjectTicketSearchNavigation() {
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  return (query: string) => {
    if (query.trim() !== "" && ["home", "rules"].includes(searchParams.get("tab") ?? "")) {
      const next = new URLSearchParams(searchParams);
      next.delete("tab");
      replaceSearchParams(next);
    }
  };
}

// Only an immediate replacement may inherit the removed field's focus.
let transferProjectSearchFocus = false;

/** Filters the board; Factory phones open the same field from their search button. */
export function ProjectBoardSearch({
  label = "Filter sessions",
  factory = false,
  onQueryChange,
  mobileProjectId,
  compact = false,
}: {
  label?: string;
  /** Factory's primary board search gets the room available beside its create action. */
  factory?: boolean;
  onQueryChange?: (query: string) => void;
  mobileProjectId?: string;
  compact?: boolean;
}) {
  const isMobile = useIsMobileViewport();
  const query = useProjectBoardSearchStore((state) => state.query);
  const setQuery = useProjectBoardSearchStore((state) => state.setQuery);
  const inputRef = useRef<HTMLInputElement>(null);
  // Settings can move the search from the header to the board, even before any typing.
  useLayoutEffect(() => {
    const input = inputRef.current;
    if (transferProjectSearchFocus && document.activeElement === document.body) input?.focus();
    transferProjectSearchFocus = false;
    return () => {
      if (input !== document.activeElement) return;
      transferProjectSearchFocus = true;
      queueMicrotask(() => {
        transferProjectSearchFocus = false;
      });
    };
  }, []);
  const field = (
    <div
      className={cn(
        "relative",
        isMobile ? "w-full" : compact ? "w-40" : factory ? "w-72 lg:w-96" : "w-56",
      )}
    >
      <SearchIcon
        aria-hidden
        className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
      />
      <Input
        ref={inputRef}
        type="search"
        value={query}
        onChange={(event) => {
          const nextQuery = event.target.value;
          setQuery(nextQuery);
          onQueryChange?.(nextQuery);
        }}
        placeholder={`${label}…`}
        aria-label={label}
        data-testid="project-board-search"
        className={cn(
          "pl-8 [&::-webkit-search-cancel-button]:appearance-none",
          compact && !query ? "pr-2" : "pr-8",
        )}
      />
      {query && (
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Clear filter"
          className="absolute top-1/2 right-1 -translate-y-1/2 text-muted-foreground"
          onClick={() => {
            setQuery("");
            inputRef.current?.focus();
          }}
        >
          <XIcon />
        </Button>
      )}
    </div>
  );
  if (isMobile) {
    return factory ? (
      <FactoryPhoneSearch key={mobileProjectId} label={label} active={query.trim() !== ""}>
        {field}
      </FactoryPhoneSearch>
    ) : null;
  }
  return field;
}

/**
 * Shows or hides the floating composer over the board. Phones open the
 * full-screen project composer instead, since it moves its pickers into the
 * header.
 */
export function ProjectNewSessionButton({
  projectName,
  canCreateSession,
}: {
  projectName: string;
  canCreateSession: boolean;
}) {
  const isMobile = useIsMobileViewport();
  const openComposer = useOpenProjectComposer(projectName, canCreateSession);
  const open = useProjectComposerStore((state) => state.open);
  const setOpen = useProjectComposerStore((state) => state.setOpen);
  if (!canCreateSession) return null;
  if (isMobile) {
    // A button, not a link: the phone header's button group hides itself when it holds no button.
    return (
      <MobileHeaderButton
        type="button"
        aria-label="New session"
        data-testid="project-new-session-button"
        className="mobile-touch-target text-muted-foreground"
        onClick={openComposer}
      >
        <MessageCirclePlusIcon className="size-5" />
      </MobileHeaderButton>
    );
  }
  return (
    <Button
      aria-expanded={open}
      data-testid="project-new-session-button"
      onClick={() => (open ? setOpen(false) : openComposer())}
    >
      <MessageCirclePlusIcon />
      New session
    </Button>
  );
}
