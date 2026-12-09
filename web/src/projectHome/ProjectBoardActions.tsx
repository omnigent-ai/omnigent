import { ProjectTicketSources } from "./ProjectTicketSources";
import { useRef, type ReactNode } from "react";
import { MessageCirclePlusIcon, PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { Link, useNavigate, useSearchParams } from "@/lib/routing";
import { ProjectCostBadge } from "./ProjectCost";
import { ProjectLeadButton } from "./ProjectLeadButton";
import { PROJECT_FILE_PARAM } from "./ProjectFileViewer";
import { ticketPanelSearch } from "./projectHomeNavigation";
import { useTicketProject } from "./useProjectTickets";
import { useClickThroughDialog } from "./useClickThroughDialog";

/**
 * The project header's creation actions; phones show icon buttons.
 */
export function ProjectBoardActions({
  projectName,
  newSessionPath,
  children,
  phoneRow = false,
}: {
  projectName: string;
  newSessionPath: string;
  /** Phone-only extra buttons, before New ticket. */
  children?: ReactNode;
  /** The phone page's own action row: labelled creation buttons. */
  phoneRow?: boolean;
}) {
  const isMobile = useIsMobileViewport();
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const { projectId, projects } = useTicketProject(projectName);
  const connections =
    !projects.isLoading && !projects.isError ? (
      <ProjectTicketSources projectId={projectId} projectName={projectName} iconOnly />
    ) : null;
  // New ticket also closes an open project file.
  const newTicketSearch = new URLSearchParams(search);
  newTicketSearch.delete(PROJECT_FILE_PARAM);
  const newTicket = ticketPanelSearch("new", newTicketSearch);
  // A modal dialog's overlay covers these buttons; pressing one closes it, then acts.
  const newTicketRef = useRef<HTMLAnchorElement>(null);
  useClickThroughDialog(newTicketRef, () => navigate(newTicket));
  if (phoneRow)
    return (
      <div
        // Named like the top bar so the tools drop their labels as they do there.
        className="@container/topbar mx-4 mb-2 flex shrink-0 items-center gap-1"
        role="group"
        aria-label="Project actions"
      >
        <ProjectLeadButton projectName={projectName} touch />
        <div className="ml-auto flex items-center gap-1">
          <NewTicketButtons
            newTicket={newTicket}
            newSessionPath={newSessionPath}
            before={connections}
            touch
          />
        </div>
      </div>
    );
  return (
    <div
      className="flex shrink-0 items-center gap-1 md:gap-3"
      role="group"
      aria-label="Project actions"
    >
      <ProjectLeadButton projectName={projectName} />
      {isMobile ? (
        <>
          {connections}
          {children}
          <Button asChild size="icon">
            <Link ref={newTicketRef} to={newTicket} aria-label="New ticket">
              <PlusIcon />
            </Link>
          </Button>
        </>
      ) : (
        <NewTicketButtons
          newTicket={newTicket}
          newSessionPath={newSessionPath}
          before={connections}
        />
      )}
    </div>
  );
}

/** Separate creation actions; covered buttons still work through a dismissible dialog. */
function NewTicketButtons({
  newTicket,
  newSessionPath,
  touch = false,
  before,
}: {
  newTicket: string;
  newSessionPath: string;
  touch?: boolean;
  before?: ReactNode;
}) {
  const navigate = useNavigate();
  const newTicketRef = useRef<HTMLAnchorElement>(null);
  const newSessionRef = useRef<HTMLAnchorElement>(null);
  useClickThroughDialog(newTicketRef, () => navigate(newTicket));
  useClickThroughDialog(newSessionRef, () => navigate(newSessionPath));
  return (
    <div className="flex shrink-0 items-center gap-2" role="group" aria-label="Create">
      <Button asChild variant="outline" size="icon" className={touch ? "size-10" : undefined}>
        <Link
          ref={newSessionRef}
          to={newSessionPath}
          aria-label="New Session"
          title="New Session"
          data-testid="project-new-session-button"
        >
          <MessageCirclePlusIcon aria-hidden />
        </Link>
      </Button>
      {before}
      <Button asChild className={touch ? "h-10" : undefined}>
        <Link ref={newTicketRef} to={newTicket}>
          <PlusIcon />
          New ticket
        </Link>
      </Button>
    </div>
  );
}

/** The week's cost and divider before the project header actions. */
export function ProjectViewTools({ projectName }: { projectName: string }) {
  const { projectId, projects } = useTicketProject(projectName);
  if (projects.isLoading || projects.isError) return null;
  return (
    <>
      <div className="shrink-0 @max-[84rem]/topbar:hidden">
        <ProjectCostBadge projectId={projectId} plain />
      </div>
      <span aria-hidden className="mx-1 h-4 w-px bg-border @max-[84rem]/topbar:hidden" />
    </>
  );
}
