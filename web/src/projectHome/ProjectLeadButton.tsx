import { useEffect, useLayoutEffect, useRef } from "react";
import { toast } from "sonner";
import { useNavigate, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { roleStartNeedsHost } from "@/lib/factoryApi";
import { FactoryAvatar } from "./FactoryAvatar";
import {
  projectBoardSessionPanelSearch,
  projectToolSearch,
  sessionPanelSurfaceChanged,
  PROJECT_LEAD_TRIGGER_ATTRIBUTE,
  PROJECT_OPEN_LEAD_PARAM,
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_PANEL_TICKET_PARAM,
} from "./projectHomeNavigation";
import { useFactoryLead, useFactoryLeadStart } from "./useFactoryLead";

/** Whether the URL names a current team session as the project's open side panel. */
export function isProjectSessionPanelOpen(search: URLSearchParams, sessionId: string): boolean {
  return (
    search.get(PROJECT_PANEL_SESSION_PARAM) === sessionId &&
    !search.has(PROJECT_PANEL_TICKET_PARAM) &&
    !search.has("tab")
  );
}

/**
 * Toggles the current Lead's session beside the board. Opening re-reads the roster first,
 * so a replaced Lead session never leaves a dead panel link.
 */
export function useProjectLeadToggle(
  projectId: string,
  { enabled = true, onOpen }: { enabled?: boolean; onOpen?: () => void } = {},
) {
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const identities = useFactoryLead(projectId, enabled);
  const { lead } = identities;
  const sessionId = lead?.active_session_id ?? null;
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
  const open = sessionId !== null && isProjectSessionPanelOpen(search, sessionId);
  const name = lead?.name ?? "";

  async function toggle() {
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
  }

  return { lead, sessionId, open, toggle };
}

/**
 * Options for the one toast a Lead request and the start behind it show, so the latest replaces
 * the rest. A toast replacing a live one keeps the fields it doesn't set, so each sets an action.
 */
function leadRequestToast(projectId: string, action?: { label: string; onClick: () => void }) {
  return { id: `project-lead-request-${projectId}`, action };
}

/**
 * Says why the Lead couldn't start. When no host is online for it, a viewer who can set the
 * project's host gets *onConnectHost* as the toast's Connect a host action.
 */
export function toastLeadStartError(
  projectId: string,
  error: unknown,
  { name = "Lead", onConnectHost }: { name?: string; onConnectHost?: () => void } = {},
): void {
  if (onConnectHost && roleStartNeedsHost(error)) {
    toast.error(
      `The ${name} needs a host to run on.`,
      leadRequestToast(projectId, { label: "Connect a host", onClick: onConnectHost }),
    );
  } else {
    const reason = error instanceof Error ? error.message : `The ${name} couldn’t start.`;
    toast.error(reason, leadRequestToast(projectId));
  }
}

/** Keeps a live Lead toast's message but drops its action, once the board it opens is gone. */
export function dropLeadToastAction(projectId: string): void {
  const options = leadRequestToast(projectId);
  const live = toast.getToasts().find((shown) => shown.id === options.id);
  if (live && "action" in live && live.action) toast.error(live.title, options);
}

/**
 * Answers a board link that asks for the Lead's chat: it opens beside the board once a fresh
 * roster read names the Lead's session. While the Lead's session starts it waits, unless the
 * viewer opens another panel meanwhile. A Lead with none opens the Team tool, which lists it
 * with the way to start it, and a toast says why it isn't running; *onConnectHost* is its
 * action when no host is online for the Lead.
 */
export function useProjectLeadRequest(projectId: string, onConnectHost?: () => void) {
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const requested = search.has(PROJECT_OPEN_LEAD_PARAM);
  const roster = useFactoryLead(projectId, requested);
  const { lead, refetch } = roster;
  const start = useFactoryLeadStart(projectId);
  // When the request arrived, and the side panels it found; one the viewer opens since wins.
  const request = useRef<{ at: number; search: URLSearchParams } | null>(null);
  const sessionId = lead?.active_session_id ?? null;
  const name = lead?.name ?? "Lead";
  const readAt = Math.max(roster.dataUpdatedAt, roster.errorUpdatedAt);
  useEffect(() => {
    if (!requested) {
      request.current = null;
      return;
    }
    if (request.current === null) {
      request.current = { at: Date.now(), search: new URLSearchParams(search) };
      // Read the roster afresh, as the Lead button does, so a replaced session never opens.
      void refetch({ cancelRefetch: false });
      return;
    }
    const next = new URLSearchParams(search);
    next.delete(PROJECT_OPEN_LEAD_PARAM);
    if (sessionPanelSurfaceChanged(request.current.search, search)) {
      replaceSearch(next);
      return;
    }
    if (start.starting || roster.isFetching || readAt < request.current.at) return;
    const toastOptions = leadRequestToast(projectId);
    if (roster.isError) {
      toast.error(`Couldn’t open ${name} chat. Try again.`, toastOptions);
      replaceSearch(next);
    } else if (sessionId !== null) {
      replaceSearch(new URLSearchParams(projectBoardSessionPanelSearch(next, sessionId)));
    } else {
      if (start.error) toastLeadStartError(projectId, start.error, { name, onConnectHost });
      else toast.info(`${name} has no session`, toastOptions);
      replaceSearch(projectToolSearch(next, "team"));
    }
  }, [
    requested,
    search,
    replaceSearch,
    refetch,
    start.starting,
    start.error,
    roster.isFetching,
    roster.isError,
    readAt,
    sessionId,
    name,
    projectId,
    onConnectHost,
  ]);
}

/** The phone header's Lead button, since phones don't show the board's tool rail. */
export function ProjectLeadButton({
  projectId,
  onOpen,
}: {
  projectId: string;
  onOpen?: () => void;
}) {
  const { lead, sessionId, open, toggle } = useProjectLeadToggle(projectId, { onOpen });
  if (!lead || !sessionId) return null;
  const name = lead.name;
  const label = open ? `Close ${name} chat` : `Open ${name} chat`;

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="icon"
          aria-label={label}
          aria-expanded={open}
          aria-controls={open ? "project-session-panel" : undefined}
          data-testid="project-lead-button"
          {...{ [PROJECT_LEAD_TRIGGER_ATTRIBUTE]: "" }}
          onClick={() => void toggle()}
        >
          <FactoryAvatar name={name} colorKey={lead.id} />
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{label}</TooltipContent>
    </Tooltip>
  );
}
