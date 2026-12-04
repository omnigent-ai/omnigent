import {
  MessageCirclePlusIcon,
  ScrollTextIcon,
  FileTextIcon,
  MoreHorizontalIcon,
  PencilIcon,
  SearchIcon,
  Settings2Icon,
  Trash2Icon,
  XIcon,
} from "lucide-react";
import { useCallback, useRef, useState } from "react";
import { create } from "zustand";
import { ProjectLandingIcon } from "@/components/ProjectIconPicker";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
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
import { useNavigate, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { MobileHeaderButton } from "@/shell/MobileHeaderButton";
import { MOBILE_GLASS_SURFACE } from "@/shell/mobileGlass";
import { SessionMenuHeader } from "@/shell/SessionMenuHeader";
import { useProjectFolderMenu } from "@/shell/Sidebar";
import { projectHomePath, projectRulesPath } from "./projectHomeNavigation";
import { useProjectTicketsEnabled, useTicketStagesEnabled } from "./useProjectTickets";
import { ProjectBoardActions, ProjectViewTools } from "./ProjectBoardActions";
import { ProjectDescriptionDialog } from "./ProjectDescriptionDialog";
import { PROJECT_PANELS, PROJECT_TOOL_PARAM } from "./ProjectSidebar";
import { useViewerId } from "@/hooks/useViewerId";
import {
  canEditMandate,
  canEditStages,
  ProjectMandateDialog,
  useProjectMandate,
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

interface ProjectBoardSearchState {
  /** Each project's search, by project name. */
  queries: Record<string, string>;
  setQuery: (projectName: string, query: string) => void;
}

/**
 * The project home's card filter; the header's search box and the page share it. Each
 * project keeps its own while the app is open, so coming back from a session restores it.
 */
export const useProjectBoardSearchStore = create<ProjectBoardSearchState>((set) => ({
  queries: {},
  setQuery: (projectName, query) =>
    set((state) => ({ queries: { ...state.queries, [projectName]: query } })),
}));

/** *projectName*'s board search and its setter. */
export function useProjectBoardSearch(projectName: string): [string, (query: string) => void] {
  const query = useProjectBoardSearchStore((state) => state.queries[projectName] ?? "");
  const setStoredQuery = useProjectBoardSearchStore((state) => state.setQuery);
  const setQuery = useCallback(
    (next: string) => setStoredQuery(projectName, next),
    [projectName, setStoredQuery],
  );
  return [query, setQuery];
}

function useProjectHomeConfig(projectName: string) {
  const { isLoading: projectsLoading, error: projectsError } = useProjects();
  const projectId = useProjectIdForName(projectName);
  const { data: config } = useProjectConfig(projectId);
  return { projectId, config, projectsLoading, projectsError };
}

/**
 * The project home's header title: its editable icon tile and name. Phones show
 * the name on one line; tablets keep it for screen readers only.
 */
export function ProjectHomeTitle({ projectName }: { projectName: string }) {
  const isMobile = useIsMobileViewport();
  const isPhone = useIsPhoneViewport();
  const { projectId, config, projectsLoading } = useProjectHomeConfig(projectName);
  if (isPhone)
    return (
      <h1 className="min-w-0 truncate px-1 text-base font-semibold text-foreground">
        {projectName}
      </h1>
    );
  if (isMobile) return <h1 className="sr-only">{projectName}</h1>;
  return (
    <div className="flex min-w-0 items-center gap-2.5">
      <ProjectLandingIcon
        projectId={projectId}
        projectName={projectName}
        config={config}
        // The PATCH replaces the whole config, so editing waits until it loads.
        // A label-only folder (`projectId === null`) has no config to lose.
        configReady={!projectsLoading && (projectId === null || config !== undefined)}
        small
      />
      {/* The name keeps a readable minimum; the actions to its right collapse first. */}
      <h1 className="min-w-24 truncate text-lg font-medium text-foreground">{projectName}</h1>
    </div>
  );
}

/** The header's right-hand actions; phones add the project actions as the session page's icon buttons. */
export function ProjectHomeHeaderActions({ projectName }: { projectName: string }) {
  const isPhone = useIsPhoneViewport();
  const tickets = useProjectTicketsEnabled();
  // Phone ticket boards keep only the menu here; the page's action row holds the rest.
  if (tickets && isPhone) return <ProjectHomeActions projectName={projectName} />;
  return (
    <>
      {tickets && <ProjectViewTools projectName={projectName} />}
      <ProjectHomeActions projectName={projectName} />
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

/** Project settings, plus an overflow menu to rename or delete the project. */
function ProjectHomeActions({ projectName }: { projectName: string }) {
  const stagesEnabled = useTicketStagesEnabled();
  const ticketsEnabled = useProjectTicketsEnabled();
  const info = useServerInfo();
  const mandateEnabled = info !== "loading" && info.project_mandate === true;
  const descriptionEnabled = info !== "loading" && info.project_description === true;
  const [editingMandate, setEditingMandate] = useState(false);
  const [editingDescription, setEditingDescription] = useState(false);
  const menuTrigger = useRef<HTMLButtonElement>(null);
  const isMobile = useIsMobileViewport();
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const { projectId, config } = useProjectHomeConfig(projectName);
  // The Rules tab needs the board and a real project; a label-only folder keeps the dialog,
  // whose save creates the project.
  const rulesPage = ticketsEnabled && projectId !== null;
  const settingsLabel = rulesPage ? "Project rules and settings" : "Project settings";
  // Members other than the owner and product approvers only read the mandate.
  const viewerId = useViewerId();
  const mandate = useProjectMandate(projectId, mandateEnabled || stagesEnabled).data;
  const mandateReadOnly = !canEditMandate(mandate, viewerId);
  const { actions, dialogs } = useProjectFolderMenu(
    projectName,
    projectId,
    config?.icon,
    // A project's link is its ID; only a label-only folder's name link follows the rename.
    (_oldName, newName) => navigate(projectHomePath(projectId ?? newName), { replace: true }),
    () => navigate("/", { replace: true }),
  );
  const buttonClass = cn("text-muted-foreground", isMobile && "mobile-touch-target");
  const iconClass = isMobile ? "size-5" : undefined;
  const itemClass = cn("mobile-touch-target", isMobile && "gap-2.5 px-2.5 py-2");
  return (
    <div className={isMobile ? "contents" : "flex shrink-0 items-center gap-0.5"}>
      {/* Non-modal on phones, as in the session header: a modal menu leaves itself the only touch target. */}
      <DropdownMenu
        modal={!isMobile}
        onOpenChange={(open) => {
          if (open) {
            actions.onMenuOpen();
          } else actions.onMenuClose();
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
            if (editingMandate || editingDescription) event.preventDefault();
            else actions.onCloseAutoFocus(event);
          }}
        >
          {isMobile && <SessionMenuHeader title={projectName} />}
          {isMobile && (
            <DropdownMenuItem
              className={itemClass}
              data-testid="project-home-settings"
              onSelect={
                rulesPage
                  ? () => navigate(projectRulesPath(projectId ?? projectName))
                  : actions.openSettings
              }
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
          <DropdownMenuItem className={itemClass} onSelect={actions.openRename}>
            <PencilIcon className="size-3.5" />
            Rename project
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          <DropdownMenuItem
            className={itemClass}
            variant="destructive"
            onSelect={actions.openDelete}
          >
            <Trash2Icon className="size-3.5" />
            Delete project
          </DropdownMenuItem>
        </DropdownMenuContent>
      </DropdownMenu>
      {/* Phones keep settings in the menu below: the header has no room beside the sidebar button. */}
      {!isMobile && (
        <Tooltip>
          <TooltipTrigger asChild>
            <MobileHeaderButton
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={settingsLabel}
              data-testid="project-home-settings"
              className={buttonClass}
              onClick={
                rulesPage
                  ? () => navigate(projectRulesPath(projectId ?? projectName))
                  : actions.openSettings
              }
            >
              <Settings2Icon className={iconClass} />
            </MobileHeaderButton>
          </TooltipTrigger>
          <TooltipContent side="bottom">{settingsLabel}</TooltipContent>
        </Tooltip>
      )}
      {dialogs}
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
  const viewerId = useViewerId();
  const mandate = useProjectMandate(projectId, enabled).data;
  const [editing, setEditing] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  if (!enabled || !canEditStages(mandate, viewerId)) return null;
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

/** Filters the board to matching cards. Desktop only; the phone header has no room. */
export function ProjectBoardSearch({ projectName }: { projectName: string }) {
  const isMobile = useIsMobileViewport();
  const [query, setQuery] = useProjectBoardSearch(projectName);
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
        placeholder="Filter sessions…"
        aria-label="Filter sessions"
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
  compact = false,
}: {
  projectName: string;
  compact?: boolean;
}) {
  const isMobile = useIsMobileViewport();
  const tickets = useProjectTicketsEnabled();
  const navigate = useNavigate();
  const newSessionPath = projectNewSessionPath(projectName);
  const open = useProjectComposerStore((state) => state.open);
  const setOpen = useProjectComposerStore((state) => state.setOpen);
  if (isMobile || compact) {
    // A button, not a link: the phone header's button group hides itself when it holds no button.
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <MobileHeaderButton
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="New session"
            data-testid="project-new-session-button"
            className={cn("text-muted-foreground", isMobile && "mobile-touch-target")}
            onClick={() => navigate(newSessionPath)}
          >
            <MessageCirclePlusIcon className={isMobile ? "size-5" : undefined} />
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
        else setOpen(!open);
      }}
    >
      <MessageCirclePlusIcon />
      New session
    </Button>
  );
}
