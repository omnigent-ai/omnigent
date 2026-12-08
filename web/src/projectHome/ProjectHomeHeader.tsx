import {
  BellIcon,
  BellOffIcon,
  Columns3Icon,
  FileTextIcon,
  MessageCirclePlusIcon,
  MoreHorizontalIcon,
  PencilIcon,
  RefreshCwIcon,
  ScrollTextIcon,
  SearchIcon,
  Settings2Icon,
  ShareIcon,
  Trash2Icon,
  XIcon,
} from "lucide-react";
import { useCallback, useRef, useState } from "react";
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
import { useProjectConfig, useProjects } from "@/hooks/useConversations";
import { useProjectIdForName } from "@/projectHome/projectRoute";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useIsPhoneViewport } from "@/hooks/useIsPhoneViewport";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { canManageShares } from "@/lib/factoryApi";
import { useNavigate, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { MobileHeaderButton } from "@/shell/MobileHeaderButton";
import { MOBILE_GLASS_SURFACE } from "@/shell/mobileGlass";
import { SessionMenuHeader } from "@/shell/SessionMenuHeader";
import { useProjectFolderMenu } from "@/shell/Sidebar";
import { projectHomePath, projectRulesPath } from "./projectHomeNavigation";
import { useFactoryFeature, useFactoryProject } from "./useFactoryProject";
import { FactoryProjectActions } from "./FactoryProjectActions";
import { FactoryConnectionsMenu } from "./FactoryConnectionsMenu";
import { FactoryShareDialog } from "./FactoryShareDialog";
import { FactoryStagesDialog } from "./FactoryStagesDialog";
import { useProjectTicketsEnabled, useTicketStagesEnabled } from "./useProjectTickets";
import { ProjectBoardActions, ProjectViewTools } from "./ProjectBoardActions";
import { ProjectDescriptionDialog } from "./ProjectDescriptionDialog";
import { PROJECT_PANELS, PROJECT_TOOL_PARAM } from "./ProjectSidebar";
import {
  ProjectMandateDialog,
  useProjectMandate,
  useProjectRulesEditing,
} from "./ProjectMandateDialog";
import { ProjectTicketStagesDialog } from "./ProjectTicketStagesDialog";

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
  /** The Factory board's card filter; the header's search box and the page share it. */
  query: string;
  setQuery: (query: string) => void;
  /** Each ticket board's card filter, by project name. */
  queries: Record<string, string>;
  setProjectQuery: (projectName: string, query: string) => void;
}

/**
 * The project home's card filters. Each project keeps its own ticket-board filter while
 * the app is open, so coming back from a session restores it.
 */
export const useProjectBoardSearchStore = create<ProjectBoardSearchState>((set) => ({
  query: "",
  setQuery: (query) => set({ query }),
  queries: {},
  setProjectQuery: (projectName, query) =>
    set((state) => ({ queries: { ...state.queries, [projectName]: query } })),
}));

/** *projectName*'s board search and its setter. */
export function useProjectBoardSearch(projectName: string): [string, (query: string) => void] {
  const query = useProjectBoardSearchStore((state) => state.queries[projectName] ?? "");
  const setStoredQuery = useProjectBoardSearchStore((state) => state.setProjectQuery);
  const setQuery = useCallback(
    (next: string) => setStoredQuery(projectName, next),
    [projectName, setStoredQuery],
  );
  return [query, setQuery];
}

/**
 * The search box's text and setter: the project's own filter when a project is named,
 * otherwise the Factory board's shared filter.
 */
function useBoardSearch(projectName: string | undefined): [string, (query: string) => void] {
  const sharedQuery = useProjectBoardSearchStore((state) => state.query);
  const setSharedQuery = useProjectBoardSearchStore((state) => state.setQuery);
  const [projectQuery, setProjectQuery] = useProjectBoardSearch(projectName ?? "");
  return projectName === undefined
    ? [sharedQuery, setSharedQuery]
    : [projectQuery, setProjectQuery];
}

function useProjectHomeConfig(projectName: string) {
  const { isLoading: projectsLoading, error: projectsError } = useProjects();
  const projectId = useProjectIdForName(projectName);
  const { data: config } = useProjectConfig(projectId);
  return { projectId, config, projectsLoading, projectsError };
}

/**
 * Whether the header shows the Factory board: Factory is on and this server has no project
 * board to show Factory projects on, or capabilities are loading.
 */
function useFactoryPath(): boolean {
  const factoryFeature = useFactoryFeature();
  const serverInfo = useServerInfo();
  return serverInfo === "loading" || (factoryFeature && serverInfo.project_tickets !== true);
}

/**
 * The header's icon tile and name, with the project actions beside it. Tablets keep the
 * name for screen readers only; phones show it on one line.
 */
export function ProjectHomeTitle({ projectName }: { projectName: string }) {
  const isMobile = useIsMobileViewport();
  const isPhone = useIsPhoneViewport();
  const { projectId, config, projectsLoading } = useProjectHomeConfig(projectName);
  const factoryPath = useFactoryPath();
  const { owner, projectId: factoryProjectId } = useFactoryProject(projectName);
  const canEditIcon = !factoryPath || owner;
  if (isPhone)
    return (
      <h1 className="min-w-0 truncate px-1 text-base font-semibold text-foreground">
        {projectName}
      </h1>
    );
  if (isMobile) return <h1 className="sr-only">{projectName}</h1>;
  return (
    <div
      data-factory-project-title={factoryProjectId !== null ? "" : undefined}
      className={cn("flex min-w-0 items-center gap-2.5", factoryProjectId !== null && "flex-1")}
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
      {/* The name keeps a readable minimum; the actions to its right collapse first. */}
      <h1 className="min-w-24 truncate text-lg font-medium text-foreground">{projectName}</h1>
      {/* One wrapper either way, so the menu stays mounted when Factory settings load. */}
      <div
        className={cn(
          "flex shrink-0 items-center gap-2",
          factoryProjectId !== null && "ml-auto pl-3",
        )}
      >
        <ProjectHomeActions projectName={projectName} />
      </div>
    </div>
  );
}

/** The header's right-hand actions; phones add the project actions as the session page's icon buttons. */
export function ProjectHomeHeaderActions({ projectName }: { projectName: string }) {
  const isMobile = useIsMobileViewport();
  const isPhone = useIsPhoneViewport();
  const tickets = useProjectTicketsEnabled();
  const factoryPath = useFactoryPath();
  const { projectId, pending, error, canEdit, canCreateSession, owner } =
    useFactoryProject(projectName);
  if (!factoryPath) {
    // Phone ticket boards keep only the menu here; the page's action row holds the rest.
    if (tickets && isPhone) return <ProjectHomeActions projectName={projectName} />;
    return (
      <>
        {tickets && <ProjectViewTools projectName={projectName} />}
        {isMobile && <ProjectHomeActions projectName={projectName} />}
        {tickets ? (
          <ProjectBoardActions
            projectName={projectName}
            newSessionPath={projectNewSessionPath(projectName)}
          >
            <ProjectNewSessionButton projectName={projectName} />
          </ProjectBoardActions>
        ) : (
          <>
            <ProjectBoardSearch projectName={projectName} />
            <ProjectNewSessionButton projectName={projectName} />
          </>
        )}
      </>
    );
  }
  let searchLabel = projectId !== null ? "Search tickets" : "Filter sessions";
  if (pending || error) searchLabel = "Search project";
  let createAction = null;
  if (projectId !== null && canEdit) {
    createAction = <FactoryProjectActions key={projectId} projectId={projectId} />;
  } else if (canCreateSession) {
    createAction = (
      <ProjectNewSessionButton projectName={projectName} canCreateSession={canCreateSession} />
    );
  }
  return (
    <>
      {/* A Factory board's own controls row holds its ticket search. */}
      {projectId === null && <ProjectBoardSearch label={searchLabel} />}
      {projectId !== null && (
        <FactoryConnectionsMenu
          key={`connections-${projectId}`}
          projectId={projectId}
          projectName={projectName}
          owner={owner}
          compact={isMobile}
          // Slack channel links need Factory's beta tier, which this server doesn't offer,
          // so the menu shows them as unavailable and never opens their settings.
          onOpenSlackSettings={() => undefined}
        />
      )}
      {createAction}
      {isMobile && <ProjectHomeActions projectName={projectName} />}
    </>
  );
}

/** The board row opens the same stage editor and permission gates as the project menu. */
export function FactoryEditStagesButton({ projectName }: { projectName: string }) {
  const { projectId, canEdit, owner } = useFactoryProject(projectName);
  const [editing, setEditing] = useState<string | null>(null);
  if (editing !== null && (editing !== projectId || !canEdit)) setEditing(null);
  if (projectId === null || !canEdit) return null;
  return (
    <>
      <Button size="sm" variant="ghost" onClick={() => setEditing(projectId)}>
        <Columns3Icon className="size-3.5" />
        Edit stages
      </Button>
      {editing !== null && editing === projectId && (
        <FactoryStagesDialog projectId={editing} owner={owner} onClose={() => setEditing(null)} />
      )}
    </>
  );
}

/**
 * Project settings, plus an overflow menu to rename or delete the project. A Factory project
 * someone shared with the caller isn't theirs to change, so those stay hidden; the flag check
 * comes first so no Factory query runs while it's off.
 */
function ProjectHomeActions({ projectName }: { projectName: string }) {
  const factoryPath = useFactoryPath();
  return factoryPath ? (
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
  projectName,
  ownerActions,
}: {
  projectName: string;
  ownerActions: boolean;
}) {
  const isMobile = useIsMobileViewport();
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const factoryPath = useFactoryPath();
  const { projectId, config } = useProjectHomeConfig(projectName);
  const factory = useFactoryProject(projectName);
  const { canCreateSession } = factory;
  const stagesProjectId = factory.canEdit ? factory.projectId : null;
  // The project the stage dialog opened for; losing access to it, or another project,
  // closes the dialog for good rather than until the access comes back.
  const [editingStages, setEditingStages] = useState<string | null>(null);
  if (editingStages !== null && editingStages !== stagesProjectId) setEditingStages(null);
  // Only a Manager, the owner included, sees or changes who the project is shared with.
  const shareProjectId =
    factory.permissionLevel !== null && canManageShares(factory.permissionLevel)
      ? factory.projectId
      : null;
  const [sharing, setSharing] = useState<string | null>(null);
  if (sharing !== null && sharing !== shareProjectId) setSharing(null);
  // Set as the menu closes, so its focus return doesn't pull focus out of the dialog.
  const opening = useRef<"stages" | "share" | null>(null);
  const menuTrigger = useRef<HTMLButtonElement>(null);
  const openComposer = useOpenProjectComposer(projectName, canCreateSession);
  const ticketsEnabled = useProjectTicketsEnabled();
  const stagesEnabled = useTicketStagesEnabled();
  const info = useServerInfo();
  const mandateEnabled = info !== "loading" && info.project_mandate === true;
  const descriptionEnabled = info !== "loading" && info.project_description === true;
  const [editingMandate, setEditingMandate] = useState(false);
  const [editingDescription, setEditingDescription] = useState(false);
  // The Rules tab needs the board and a real project; a label-only folder keeps the dialog,
  // whose save creates the project.
  const rulesPage = ticketsEnabled && projectId !== null;
  const settingsLabel = rulesPage ? "Project rules and settings" : "Project settings";
  // Members who may not change the mandate only read it.
  const mandate = useProjectMandate(projectId, mandateEnabled || stagesEnabled).data;
  const mandateReadOnly = !useProjectRulesEditing(projectName, mandate).mandate;
  const { actions, dialogs } = useProjectFolderMenu(
    projectName,
    projectId,
    config?.icon,
    // A ticket board links a project by its ID; a Factory project and a label-only folder by name.
    (_oldName, newName) =>
      navigate(projectHomePath(!factoryPath && projectId !== null ? projectId : newName), {
        replace: true,
      }),
    () => navigate("/", { replace: true }),
  );
  useProjectHomePaletteCommands(
    projectName,
    ownerActions ? actions : null,
    canCreateSession ? openComposer : null,
  );
  const buttonClass = cn("text-muted-foreground", isMobile && "mobile-touch-target");
  const iconClass = isMobile ? "size-5" : undefined;
  const itemClass = cn("mobile-touch-target", isMobile && "gap-2.5 px-2.5 py-2");
  const openSettings = rulesPage
    ? () => navigate(projectRulesPath(projectId ?? projectName))
    : actions.openSettings;
  // A shared project's Editor still edits its stages; the rest is the owner's.
  if (!ownerActions && stagesProjectId === null && shareProjectId === null) return null;
  return (
    <div className={isMobile ? "contents" : "flex shrink-0 items-center gap-0.5"}>
      {/* Ticket-board phones keep settings in the menu; the header has no room for them. */}
      {ownerActions && (factoryPath || !isMobile) && (
        <Tooltip>
          <TooltipTrigger asChild>
            <MobileHeaderButton
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={settingsLabel}
              data-testid="project-home-settings"
              className={buttonClass}
              onClick={openSettings}
            >
              <Settings2Icon className={iconClass} />
            </MobileHeaderButton>
          </TooltipTrigger>
          <TooltipContent side="bottom">{settingsLabel}</TooltipContent>
        </Tooltip>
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
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label={`Project actions for ${projectName}`}
            data-testid="project-home-actions"
            className={buttonClass}
          >
            <MoreHorizontalIcon className={iconClass} />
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
            if (dialog !== null) {
              event.preventDefault();
              opening.current = null;
              if (dialog === "stages") setEditingStages(stagesProjectId);
              else setSharing(shareProjectId);
            } else if (editingMandate || editingDescription) event.preventDefault();
            else actions.onCloseAutoFocus(event);
          }}
        >
          {isMobile && <SessionMenuHeader title={projectName} />}
          {ownerActions && isMobile && !factoryPath && (
            <DropdownMenuItem
              className={itemClass}
              data-testid="project-home-settings"
              onSelect={openSettings}
            >
              <Settings2Icon className="size-3.5" />
              {settingsLabel}
            </DropdownMenuItem>
          )}
          {/* A phone has no tools rail, so its tools open from here. */}
          {isMobile &&
            ticketsEnabled &&
            PROJECT_PANELS.map(({ id, label, Icon }) => (
              <DropdownMenuItem
                key={id}
                className={itemClass}
                onSelect={() => {
                  const next = new URLSearchParams(search);
                  next.set(PROJECT_TOOL_PARAM, id);
                  replaceSearch(next);
                }}
              >
                <Icon className="size-3.5" />
                {label}
              </DropdownMenuItem>
            ))}
          {isMobile && <DropdownMenuSeparator />}
          {mandateEnabled && (
            <DropdownMenuItem
              className={itemClass}
              data-testid="project-edit-mandate"
              onSelect={() => setEditingMandate(true)}
            >
              <ScrollTextIcon className="size-3.5" />
              {mandateReadOnly ? "View mandate" : "Edit mandate"}
            </DropdownMenuItem>
          )}
          {descriptionEnabled && (
            <DropdownMenuItem
              className={itemClass}
              data-testid="project-edit-description"
              onSelect={() => setEditingDescription(true)}
            >
              <FileTextIcon className="size-3.5" />
              Project description
            </DropdownMenuItem>
          )}
          {(mandateEnabled || descriptionEnabled) && <DropdownMenuSeparator />}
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
      {dialogs}
      {editingStages !== null && editingStages === stagesProjectId && (
        <FactoryStagesDialog
          projectId={editingStages}
          owner={factory.owner}
          onClose={() => setEditingStages(null)}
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
      {editingMandate && (
        <ProjectMandateDialog
          projectName={projectName}
          onClose={() => setEditingMandate(false)}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            menuTrigger.current?.focus();
          }}
        />
      )}
      {editingDescription && (
        <ProjectDescriptionDialog
          projectName={projectName}
          onClose={() => setEditingDescription(false)}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            menuTrigger.current?.focus();
          }}
        />
      )}
    </div>
  );
}

/** Stage editing lives with the board's search and filters. */
export function ProjectEditStagesButton({ projectName }: { projectName: string }) {
  const enabled = useTicketStagesEnabled();
  const { projectId } = useProjectHomeConfig(projectName);
  const mandate = useProjectMandate(projectId, enabled).data;
  const canEdit = useProjectRulesEditing(projectName, mandate).stages;
  const [editing, setEditing] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  if (!enabled || !canEdit) return null;
  return (
    <>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            ref={trigger}
            variant="ghost"
            aria-label="Edit stages"
            onClick={() => setEditing(true)}
          >
            <PencilIcon className="size-3.5" aria-hidden />
            {/* A narrow toolbar keeps the icon, named by its label and tooltip, so it fits one row. */}
            <span className="text-optical sm:@max-[72rem]/topbar:hidden">Edit stages</span>
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">Edit stages</TooltipContent>
      </Tooltip>
      {editing && (
        <ProjectTicketStagesDialog
          projectName={projectName}
          onClose={() => setEditing(false)}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            trigger.current?.focus();
          }}
        />
      )}
    </>
  );
}

/**
 * Filters the board to matching cards. Desktop only; the phone header has no room. Without a
 * project name it filters the Factory board's shared search.
 */
export function ProjectBoardSearch({
  projectName,
  label = "Filter sessions",
}: {
  projectName?: string;
  label?: string;
}) {
  const isMobile = useIsMobileViewport();
  const [query, setQuery] = useBoardSearch(projectName);
  const inputRef = useRef<HTMLInputElement>(null);
  if (isMobile) return null;
  return (
    <div className="relative w-56">
      <SearchIcon
        aria-hidden
        className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
      />
      <Input
        ref={inputRef}
        type="search"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        placeholder={`${label}…`}
        aria-label={label}
        data-testid="project-board-search"
        className="pr-8 pl-8 [&::-webkit-search-cancel-button]:appearance-none"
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
}

export function projectNewSessionPath(projectName: string) {
  return `/?project=${encodeURIComponent(projectName)}`;
}

/** Ticket boards and phones use the full project composer; desktop session boards keep it floating. */
export function ProjectNewSessionButton({
  projectName,
  canCreateSession = true,
  compact = false,
}: {
  projectName: string;
  canCreateSession?: boolean;
  compact?: boolean;
}) {
  const isMobile = useIsMobileViewport();
  const tickets = useProjectTicketsEnabled();
  const navigate = useNavigate();
  const newSessionPath = projectNewSessionPath(projectName);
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
        onClick={() => navigate(newSessionPath)}
      >
        <MessageCirclePlusIcon className="size-5" />
      </MobileHeaderButton>
    );
  }
  if (compact) {
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <MobileHeaderButton
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="New session"
            data-testid="project-new-session-button"
            className="text-muted-foreground"
            onClick={() => navigate(newSessionPath)}
          >
            <MessageCirclePlusIcon />
          </MobileHeaderButton>
        </TooltipTrigger>
        <TooltipContent side="bottom">New session</TooltipContent>
      </Tooltip>
    );
  }
  return (
    <Button
      aria-expanded={tickets ? undefined : open}
      data-testid="project-new-session-button"
      onClick={() => {
        if (tickets) navigate(newSessionPath);
        else if (open) setOpen(false);
        else openComposer();
      }}
    >
      <MessageCirclePlusIcon />
      New session
    </Button>
  );
}
