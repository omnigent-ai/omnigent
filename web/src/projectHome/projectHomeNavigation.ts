/** Shared links carry identity because names can collide across owners. */
export const PROJECT_ID_PARAM = "projectId";

export function projectHomePath(projectName: string, projectId?: string): string {
  const path = `/projects/${encodeURIComponent(projectName)}`;
  return projectId ? `${path}?${new URLSearchParams({ [PROJECT_ID_PARAM]: projectId })}` : path;
}

/** The project home's query parameter naming the session in its side panel. */
export const PROJECT_PANEL_SESSION_PARAM = "session";

/** The Factory project home's query parameter asking it to open the Lead's chat beside the board. */
export const PROJECT_OPEN_LEAD_PARAM = "lead";

/** *search* asking the board to open the Lead's chat beside it, once the Lead has a session. */
export function projectOpenLeadSearch(search: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(search);
  next.set(PROJECT_OPEN_LEAD_PARAM, "open");
  return next;
}

/** A project home link whose board opens the Lead's chat once the Lead has a session. */
export function projectLeadHomePath(projectName: string, projectId?: string): string {
  const [path, query = ""] = projectHomePath(projectName, projectId).split("?");
  return `${path}?${projectOpenLeadSearch(new URLSearchParams(query))}`;
}

/** Without a session the board resolves the Lead request or offers recovery in Team. */
export function projectLeadLandingPath(
  projectName: string,
  projectId: string,
  sessionId: string | undefined,
  projectKanban: boolean,
): string | null {
  if (sessionId) return `/c/${encodeURIComponent(sessionId)}`;
  return projectKanban ? projectLeadHomePath(projectName, projectId) : null;
}

/** A relative link that opens a session in the project home's side panel. */
export function projectSessionPanelSearch(sessionId: string): string {
  return `?${new URLSearchParams({ [PROJECT_PANEL_SESSION_PARAM]: sessionId })}`;
}

/** The board search with a team session open and conflicting side surfaces closed. */
export function projectBoardSessionPanelSearch(search: URLSearchParams, sessionId: string): string {
  const next = new URLSearchParams(search);
  next.set(PROJECT_PANEL_SESSION_PARAM, sessionId);
  for (const key of SESSION_PANEL_CLOSES) next.delete(key);
  return next.toString();
}

/** The project home's query parameter naming the ticket in its side panel. */
export const PROJECT_PANEL_TICKET_PARAM = "ticket";
/** Reserved panel state; real ticket IDs are hexadecimal. */
export const FACTORY_NEW_TICKET = "new";

/** A relative link that opens a ticket in a Factory project home's side panel. */
export function projectTicketPanelSearch(ticketId: string, search = new URLSearchParams()): string {
  const next = new URLSearchParams(search);
  next.set(PROJECT_PANEL_TICKET_PARAM, ticketId);
  next.delete(PROJECT_PANEL_SESSION_PARAM);
  next.delete(PROJECT_PANEL_CHAT_PARAM);
  next.delete("event");
  return `?${next}`;
}

/** The Factory project home's query parameter naming a role chat open over its ticket. */
export const PROJECT_PANEL_CHAT_PARAM = "chat";

/** A relative link that opens a session's chat in a Factory ticket's panel, back to the ticket. */
export function projectTicketChatSearch(
  ticketId: string,
  sessionId: string,
  search = new URLSearchParams(),
): string {
  const next = new URLSearchParams(search);
  next.set(PROJECT_PANEL_TICKET_PARAM, ticketId);
  next.set(PROJECT_PANEL_CHAT_PARAM, sessionId);
  return `?${next}`;
}

/** The Factory project home's query parameter naming its open tool. */
export const PROJECT_TOOL_PARAM = "tool";

const SESSION_PANEL_CLOSES = [
  PROJECT_PANEL_TICKET_PARAM,
  PROJECT_PANEL_CHAT_PARAM,
  "event",
  PROJECT_TOOL_PARAM,
  "tab",
];

/** Whether side-panel state changed while a project session was resolving. */
export function sessionPanelSurfaceChanged(
  before: URLSearchParams,
  after: URLSearchParams,
): boolean {
  return [PROJECT_PANEL_SESSION_PARAM, ...SESSION_PANEL_CLOSES].some(
    (key) => before.get(key) !== after.get(key),
  );
}

/** Marks the project's ⋯ menu trigger, where focus returns when a phone closes a tool. */
export const PROJECT_ACTIONS_TRIGGER_ATTRIBUTE = "data-project-actions-trigger";

/** Marks the Lead chat trigger, where focus returns after its panel closes. */
export const PROJECT_LEAD_TRIGGER_ATTRIBUTE = "data-project-lead-trigger";

/**
 * *search* with *tool* open. Files also closes the ticket and chat, since Files hides while
 * a ticket is open; the other tools share the board with a ticket.
 */
export function projectToolSearch(search: URLSearchParams, tool: string): URLSearchParams {
  const next = new URLSearchParams(search);
  next.set(PROJECT_TOOL_PARAM, tool);
  next.delete(PROJECT_PANEL_SESSION_PARAM);
  if (tool === "files") {
    next.delete(PROJECT_PANEL_TICKET_PARAM);
    next.delete(PROJECT_PANEL_CHAT_PARAM);
  }
  return next;
}

/**
 * The search with an old `view=files` link's Files view rewritten to the Files tool in place,
 * keeping its folder and other parameters in their order; null when the link names no such view.
 */
export function withLegacyFilesTool(search: URLSearchParams): URLSearchParams | null {
  if (search.get("view") !== "files") return null;
  const next = new URLSearchParams();
  for (const [key, value] of search) {
    if (key === "view") next.set(PROJECT_TOOL_PARAM, "files");
    else if (key !== PROJECT_TOOL_PARAM) next.append(key, value);
  }
  return next;
}

/** The project a `…/projects/<name>` pathname opens, under any mount path; null elsewhere. */
export function projectNameFromHomePath(pathname: string): string | null {
  const match = /\/projects\/([^/]+)\/?$/.exec(pathname);
  if (!match) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return null;
  }
}
