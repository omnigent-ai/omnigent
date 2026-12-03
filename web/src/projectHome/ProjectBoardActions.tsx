import { useLayoutEffect, useRef, type ReactNode } from "react";
import { create } from "zustand";
import { MessageCirclePlusIcon, PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { Link, useNavigate, useSearchParams } from "@/lib/routing";
import { ProjectCostBadge } from "./ProjectCost";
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
  // New ticket also closes an open project file.
  const newTicketSearch = new URLSearchParams(search);
  newTicketSearch.delete(PROJECT_FILE_PARAM);
  const newTicket = ticketPanelSearch("new", newTicketSearch);
  // A modal dialog's overlay covers these buttons; pressing one closes it, then acts.
  const newTicketRef = useRef<HTMLAnchorElement>(null);
  useClickThroughDialog(newTicketRef, () => navigate(newTicket));
  const toolsElsewhere = useViewToolsHostStore((state) => state.hosts > 0);
  if (phoneRow)
    return (
      <div
        // Named like the top bar so the tools drop their labels as they do there.
        className="@container/topbar mx-4 mb-2 flex shrink-0 items-center gap-1"
        role="group"
        aria-label="Project actions"
      >
        <div className="ml-auto flex items-center gap-1">
          <NewTicketButtons newTicket={newTicket} newSessionPath={newSessionPath} touch />
        </div>
      </div>
    );
  return (
    <div
      className="flex shrink-0 items-center gap-1 md:gap-3"
      role="group"
      aria-label="Project actions"
    >
      {isMobile ? (
        <>
          {children}
          <Button asChild size="icon">
            <Link ref={newTicketRef} to={newTicket} aria-label="New ticket">
              <PlusIcon />
            </Link>
          </Button>
        </>
      ) : (
        <>
          {!toolsElsewhere && <ProjectViewTools projectName={projectName} host={false} />}
          <NewTicketButtons newTicket={newTicket} newSessionPath={newSessionPath} />
        </>
      )}
    </div>
  );
}

/** Separate creation actions; covered buttons still work through a dismissible dialog. */
function NewTicketButtons({
  newTicket,
  newSessionPath,
  touch = false,
}: {
  newTicket: string;
  newSessionPath: string;
  touch?: boolean;
}) {
  const navigate = useNavigate();
  const newTicketRef = useRef<HTMLAnchorElement>(null);
  const newSessionRef = useRef<HTMLAnchorElement>(null);
  useClickThroughDialog(newTicketRef, () => navigate(newTicket));
  useClickThroughDialog(newSessionRef, () => navigate(newSessionPath));
  return (
    <div className="flex shrink-0 items-center gap-2" role="group" aria-label="Create">
      <Button asChild variant="outline" className={touch ? "h-10" : undefined}>
        <Link ref={newSessionRef} to={newSessionPath} data-testid="project-new-session-button">
          <MessageCirclePlusIcon />
          New Session
        </Link>
      </Button>
      <Button asChild className={touch ? "h-10" : undefined}>
        <Link ref={newTicketRef} to={newTicket}>
          <PlusIcon />
          New ticket
        </Link>
      </Button>
    </div>
  );
}

interface ViewToolsHostState {
  hosts: number;
  setHosts: (update: (hosts: number) => number) => void;
}

/** How many view toolbars hold the tools; with none (a full-page ticket) the top bar keeps them. */
const useViewToolsHostStore = create<ViewToolsHostState>((set) => ({
  hosts: 0,
  setHosts: (update) => set((state) => ({ hosts: update(state.hosts) })),
}));

/** The week's cost at the view toolbar's right end on desktop. */
export function ProjectViewTools({
  projectName,
  host = true,
}: {
  projectName: string;
  /** The toolbar's copy; the top bar's fallback copy passes false. */
  host?: boolean;
}) {
  const { projectId, projects } = useTicketProject(projectName);
  const setHosts = useViewToolsHostStore((state) => state.setHosts);
  // Before paint, so the tools never show in both places.
  useLayoutEffect(() => {
    if (!host) return;
    setHosts((hosts) => hosts + 1);
    return () => setHosts((hosts) => hosts - 1);
  }, [host, setHosts]);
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
