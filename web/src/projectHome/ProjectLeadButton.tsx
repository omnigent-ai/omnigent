import { useEffect, useRef, useState } from "react";
import { PersonaAvatar } from "@/components/PersonaAvatar";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { LEAD_IDENTITY_ID } from "@/lib/projectsApi";
import { useLocation, useNavigate, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  closedPanelSearch,
  PROJECT_PANEL_SESSION_PARAM,
  projectHomePath,
  projectOrchestratorPath,
} from "./projectHomeNavigation";
import { useProjectRecord } from "./useProjectAgentSession";
import { useProjectIdentities } from "./useProjectIdentities";
import { useTicketProject } from "./useProjectTickets";
import { routerLabel } from "./ticketStall";

/** How long the button stays highlighted after the Lead's chat closes, to show where it went. */
export const LEAD_CLOSED_HIGHLIGHT_MS = 1600;

/** Whether this location shows the Lead's chat beside the project's view. */
export function isLeadChatOpen(pathname: string, search: URLSearchParams): boolean {
  return (
    /\/projects\/[^/]+\/orchestrator\/?$/.test(pathname) &&
    !search.has("ticket") &&
    !search.has(PROJECT_PANEL_SESSION_PARAM)
  );
}

/**
 * Opens and closes the Lead's chat beside the board, named after the Lead. It shows
 * pressed while the chat is open, and glows briefly once it closes. Hidden when the
 * project removed its Lead.
 */
export function ProjectLeadButton({
  projectName,
  touch = false,
}: {
  projectName: string;
  /** The phone page's action row: a taller touch target. */
  touch?: boolean;
}) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const [search] = useSearchParams();
  const { projectId } = useTicketProject(projectName);
  const project = useProjectRecord(projectId).data;
  const identities = useProjectIdentities(project && !project.lead_removed ? projectId : null);
  const name =
    identities.data?.find((identity) => identity.builtin || identity.id === LEAD_IDENTITY_ID)
      ?.name || "Lead";
  const open = isLeadChatOpen(pathname, search);
  const [highlight, setHighlight] = useState(false);
  const wasOpen = useRef(open);
  useEffect(() => {
    const closed = wasOpen.current && !open;
    wasOpen.current = open;
    setHighlight(closed);
    if (!closed) return;
    const timer = window.setTimeout(() => setHighlight(false), LEAD_CLOSED_HIGHLIGHT_MS);
    return () => window.clearTimeout(timer);
  }, [open]);
  if (projectId === null || !project || project.lead_removed) return null;
  const label = open ? "Close the chat" : `Chat with ${routerLabel(name)}`;
  function toggle() {
    if (!projectId) return;
    if (open) {
      const next = closedPanelSearch(search, { hasHome: false });
      navigate(`${projectHomePath(projectId)}${next.size ? `?${next}` : ""}`, { replace: true });
    } else navigate(projectOrchestratorPath(projectId, search));
  }
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="outline"
          aria-expanded={open}
          data-testid="project-lead-button"
          data-highlight={highlight || undefined}
          className={cn(
            "gap-1.5 pl-1.5",
            touch && "h-10 pl-2",
            highlight && "border-brand-accent/70 ring-3 ring-brand-accent/30",
          )}
          onClick={toggle}
        >
          <PersonaAvatar name={name} size="xs" />
          <span className="max-w-32 truncate">{name}</span>
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{label}</TooltipContent>
    </Tooltip>
  );
}
