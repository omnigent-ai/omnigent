import type { ProjectIdentity } from "@/lib/factoryApi";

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

/** The search with a team session open beside the current view and conflicting side surfaces closed. */
export function projectBoardSessionPanelSearch(search: URLSearchParams, sessionId: string): string {
  const next = new URLSearchParams(search);
  next.set(PROJECT_PANEL_SESSION_PARAM, sessionId);
  for (const key of SESSION_PANEL_CLOSES) next.delete(key);
  return next.toString();
}

function stateRecord(state: unknown): Record<string, unknown> {
  return typeof state === "object" && state !== null ? (state as Record<string, unknown>) : {};
}

/** The unretired role in *roster* whose live session is *sessionId*, which a Back can name. */
export function liveRoleForSession(
  roster: readonly ProjectIdentity[] | undefined,
  sessionId: string | null,
): ProjectIdentity | null {
  if (sessionId === null) return null;
  return (
    roster?.find((identity) => !identity.retired && identity.active_session_id === sessionId) ??
    null
  );
}

const PREVIOUS_PANEL_SESSION_STATE = "previousPanelSession";

/** The session the side panel showed before it moved to this history entry's, if any. */
export function previousPanelSession(state: unknown): string | null {
  const previous = stateRecord(state)[PREVIOUS_PANEL_SESSION_STATE];
  return typeof previous === "string" ? previous : null;
}

/** *state* noting that the side panel moved to this entry from *sessionId*. */
export function withPreviousPanelSession(state: unknown, sessionId: string) {
  return { ...stateRecord(state), [PREVIOUS_PANEL_SESSION_STATE]: sessionId };
}

const RESTORED_VIEW_STATE = "restoredView";

/** For an entry that reopened a remembered view: the ticket it reopened, or "" for none. */
export function restoredView(state: unknown): string | null {
  const ticketId = stateRecord(state)[RESTORED_VIEW_STATE];
  return typeof ticketId === "string" ? ticketId : null;
}

/** *state* noting that this entry reopened a remembered view, with *ticketId* if any. */
export function withRestoredView(state: unknown, ticketId: string | null) {
  return { ...stateRecord(state), [RESTORED_VIEW_STATE]: ticketId ?? "" };
}

const TEAM_EDITOR_RETURN_STATE = "teamEditorReturn";

/** The chat whose team card opened the team editor, kept on the editor's history entry. */
export interface TeamEditorReturn {
  /** The chat's session; Back names its role while that role's live session is this one. */
  sessionId: string;
  /** History entries back to the chat: one, plus one per Config entry pushed since. */
  steps: number;
}

/** Location state for a Config entry *steps* back from the chat with *sessionId*. */
export function teamEditorReturnState(sessionId: string, steps = 1) {
  return { [TEAM_EDITOR_RETURN_STATE]: { sessionId, steps } satisfies TeamEditorReturn };
}

/** The chat a team card opened this Config entry from, or `null` if none did. */
export function teamEditorReturn(state: unknown): TeamEditorReturn | null {
  const { sessionId, steps } = stateRecord(stateRecord(state)[TEAM_EDITOR_RETURN_STATE]);
  if (typeof sessionId !== "string" || typeof steps !== "number") return null;
  return Number.isInteger(steps) && steps >= 1 ? { sessionId, steps } : null;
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
];

/** Whether side-panel state changed while a project session was resolving. */
export function sessionPanelSurfaceChanged(
  before: URLSearchParams,
  after: URLSearchParams,
): boolean {
  return [PROJECT_PANEL_SESSION_PARAM, ...SESSION_PANEL_CLOSES, "tab"].some(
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

export const CONNECTIONS_PAGE_PARAM = "connections";
export const CONNECTION_ID_PARAM = "connection";

/** Open the verified managing connection without resolving its project name over HTTP. */
export function projectConnectionPath(
  name: string,
  projectId: string,
  provider: string,
  id: string,
) {
  const [path, query] = projectHomePath(name, projectId).split("?");
  const search = new URLSearchParams(query);
  search.set(CONNECTIONS_PAGE_PARAM, provider);
  search.set(CONNECTION_ID_PARAM, id);
  return `${path}?${search}`;
}
