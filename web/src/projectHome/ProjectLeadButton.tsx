import { useEffect, useLayoutEffect, useRef } from "react";
import { toast } from "sonner";
import { useNavigate, useSearchParams } from "@/lib/routing";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { FactoryAvatar } from "./FactoryAvatar";
import {
  projectBoardSessionPanelSearch,
  sessionPanelSurfaceChanged,
  PROJECT_LEAD_TRIGGER_ATTRIBUTE,
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_PANEL_TICKET_PARAM,
} from "./projectHomeNavigation";
import { useFactoryLead } from "./useFactoryLead";

/** Whether the URL names a current team session as the project's open side panel. */
export function isProjectSessionPanelOpen(search: URLSearchParams, sessionId: string): boolean {
  return (
    search.get(PROJECT_PANEL_SESSION_PARAM) === sessionId &&
    !search.has(PROJECT_PANEL_TICKET_PARAM) &&
    !search.has("tab")
  );
}

/** Opens the current Lead's session beside the board; absent Leads leave no dead action. */
export function ProjectLeadButton({
  projectId,
  compact = false,
  onOpen,
}: {
  projectId: string;
  compact?: boolean;
  onOpen?: () => void;
}) {
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const identities = useFactoryLead(projectId);
  const { lead } = identities;
  const sessionId = lead?.active_session_id;
  const mounted = useRef(true);
  const opening = useRef<{ projectId: string; request: symbol } | null>(null);
  const surface = useRef({ projectId, search });
  useLayoutEffect(() => {
    const previous = surface.current;
    const changed =
      previous.projectId !== projectId || sessionPanelSurfaceChanged(previous.search, search);
    surface.current = { projectId, search };
    if (changed) opening.current = null;
  }, [projectId, search]);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  if (!lead || !sessionId) return null;
  const name = lead.name;
  const open = isProjectSessionPanelOpen(search, sessionId);
  const label = open ? `Close ${name} chat` : `Open ${name} chat`;

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size={compact ? "icon" : "default"}
          aria-label={compact ? label : undefined}
          aria-expanded={open}
          aria-controls={open ? "project-session-panel" : undefined}
          data-testid="project-lead-button"
          {...{ [PROJECT_LEAD_TRIGGER_ATTRIBUTE]: "" }}
          className={compact ? undefined : "gap-1.5 pl-1.5"}
          onClick={async () => {
            if (open) {
              const next = new URLSearchParams(search);
              next.delete(PROJECT_PANEL_SESSION_PARAM);
              void navigate({ search: next.size ? `?${next}` : "" }, { replace: true });
              return;
            }
            if (opening.current?.projectId === projectId) return;
            const request = Symbol();
            opening.current = { projectId, request };
            const initialSearch = new URLSearchParams(search);
            try {
              const result = await identities.refetch();
              const current = surface.current;
              if (
                opening.current?.request !== request ||
                !mounted.current ||
                current.projectId !== projectId ||
                sessionPanelSurfaceChanged(initialSearch, current.search)
              )
                return;
              if (result.isError) {
                toast.error(`Couldn’t open ${name} chat. Try again.`);
                return;
              }
              const nextSessionId = result.data?.data.find(
                (identity) => identity.is_lead,
              )?.active_session_id;
              if (!nextSessionId) {
                toast.info(`${name} has no session`);
                return;
              }
              onOpen?.();
              void navigate({
                search: `?${projectBoardSessionPanelSearch(current.search, nextSessionId)}`,
              });
            } finally {
              if (opening.current?.request === request) opening.current = null;
            }
          }}
        >
          <FactoryAvatar name={name} colorKey={lead.id} />
          {!compact && <span className="max-w-32 truncate">{name}</span>}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{label}</TooltipContent>
    </Tooltip>
  );
}
