export function projectHomePath(projectName: string): string {
  return `/projects/${encodeURIComponent(projectName)}`;
}

/** The project home's query parameter naming the session in its side panel. */
export const PROJECT_PANEL_SESSION_PARAM = "session";

/** A relative link that opens a session in the project home's side panel. */
export function projectSessionPanelSearch(sessionId: string): string {
  return `?${new URLSearchParams({ [PROJECT_PANEL_SESSION_PARAM]: sessionId })}`;
}

/** The project home's query parameter naming the ticket in its side panel. */
export const PROJECT_PANEL_TICKET_PARAM = "ticket";
/** Reserved panel state; real ticket IDs are hexadecimal. */
export const FACTORY_NEW_TICKET = "new";

/** A relative link that opens a ticket in a Factory project home's side panel. */
export function projectTicketPanelSearch(ticketId: string): string {
  return `?${new URLSearchParams({ [PROJECT_PANEL_TICKET_PARAM]: ticketId })}`;
}

/** The Factory project home's query parameter naming a role chat open over its ticket. */
export const PROJECT_PANEL_CHAT_PARAM = "chat";

/** A relative link that opens a session's chat in a Factory ticket's panel, back to the ticket. */
export function projectTicketChatSearch(ticketId: string, sessionId: string): string {
  return `?${new URLSearchParams({
    [PROJECT_PANEL_TICKET_PARAM]: ticketId,
    [PROJECT_PANEL_CHAT_PARAM]: sessionId,
  })}`;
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
