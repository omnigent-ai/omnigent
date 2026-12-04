/** A project's board; *projectRef* is its ID, or a label-only project's name. */
export function projectHomePath(projectRef: string): string {
  return `/projects/${encodeURIComponent(projectRef)}`;
}

export function projectOrchestratorPath(
  projectName: string,
  search = new URLSearchParams(),
): string {
  const next = new URLSearchParams(search);
  for (const key of [
    "ticket",
    "session",
    "view",
    "orchestrator",
    "agent",
    PROJECT_PANEL_PERSONA_PARAM,
  ])
    next.delete(key);
  return `${projectHomePath(projectName)}/orchestrator${next.size ? `?${next}` : ""}`;
}

/** Compatibility with project-chat links through 0.25.0; new links use the side-panel route. */
export function isLegacyOrchestratorLink(search: URLSearchParams): boolean {
  return (
    search.get("view") === "chat" || search.has("orchestrator") || search.get("agent") === "primary"
  );
}

/** Query parameter naming the activity position of a ticket's open question to scroll to. */
export const TICKET_ASK_PARAM = "ask";

/** The project home's query parameter selecting a view other than the board. */
export const PROJECT_TAB_PARAM = "tab";
export const PROJECT_SUMMARY_TAB = "summary";
export const PROJECT_FILES_TAB = "files";
export const PROJECT_RULES_TAB = "rules";
/** Names the board when the project has a Home page, which a bare project link opens. */
export const PROJECT_BOARD_TAB = "board";

/** The Files view's query parameter naming the open folder; absent is the top level. */
export const PROJECT_FOLDER_PARAM = "folder";

/** The project home's views: its Home page, the board, Summary, Files and the Rules. */
export type ProjectHomeView = "home" | "board" | "summary" | "files" | "rules";

// Open files and sidebar tools do not change the main view.
const VIEWER_PARAMS = new Set(["artifact", "attachment", "full", "comment", "panel", "folder"]);

/**
 * The view a project home's search selects; anything unknown is the board. A project
 * with a Home page opens on it, but a link naming a ticket, session or filter keeps the board.
 */
export function projectHomeView(
  search: URLSearchParams,
  { hasHome = false }: { hasHome?: boolean } = {},
): ProjectHomeView {
  // The ticket panel lives on the board; the tab says where to go once it closes.
  if (search.has("ticket")) return "board";
  if (search.get("panel") === "rules") return "rules";
  const tab = search.get(PROJECT_TAB_PARAM);
  if (tab === PROJECT_SUMMARY_TAB) return "summary";
  if (tab === PROJECT_FILES_TAB) return "files";
  if (tab === PROJECT_RULES_TAB) return "rules";
  if (tab !== null || !hasHome) return "board";
  return [...search.keys()].every((key) => VIEWER_PARAMS.has(key) || PANEL_KEEPS_VIEW.has(key))
    ? "home"
    : "board";
}

/** The project's "How this project works" page. */
export function projectRulesPath(projectName: string): string {
  return `${projectHomePath(projectName)}?${PROJECT_TAB_PARAM}=${PROJECT_RULES_TAB}`;
}

/** The project home's query parameter naming the session in its side panel. */
export const PROJECT_PANEL_SESSION_PARAM = "session";

/** The project home's query parameter naming a persona's session open in the side chat. */
export const PROJECT_PANEL_PERSONA_PARAM = "persona";

/** The project page's query parameter naming the open project tool (Files, Automations, Agent team). */
export const PROJECT_TOOL_PARAM = "panel";

/** *search* without an open project tool: a chat opened from the tools panel takes its place. */
export function withoutProjectTool(search: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(search);
  next.delete(PROJECT_TOOL_PARAM);
  return next;
}

// A team member's side chat opens beside any view, so it keeps the one it was opened from.
const PANEL_KEEPS_VIEW = new Set([PROJECT_PANEL_PERSONA_PARAM]);

/** The board with a persona's session open in the side chat, like the Lead's. */
export function personaPanelPath(
  projectName: string,
  sessionId: string,
  search = new URLSearchParams(),
): string {
  const next = new URLSearchParams(search);
  for (const key of [
    "ticket",
    TICKET_ASK_PARAM,
    PROJECT_PANEL_SESSION_PARAM,
    "view",
    "orchestrator",
    "agent",
  ])
    next.delete(key);
  next.set(PROJECT_PANEL_PERSONA_PARAM, sessionId);
  return `${projectHomePath(projectName)}?${next}`;
}

export function ticketSelectionIds(search: URLSearchParams): string[] {
  return [...new Set((search.get("tickets") ?? "").split(",").filter(Boolean))];
}

export function ticketBatchSearch(ticketIds: readonly string[]): string {
  const next = new URLSearchParams({ view: "board" });
  if (ticketIds.length) next.set("tickets", [...new Set(ticketIds)].join(","));
  return `?${next}`;
}

export function ticketPanelSearch(ticketId: string, search = new URLSearchParams()): string {
  const next = new URLSearchParams(search);
  // The tab stays, so closing the ticket returns to the tab it was opened from.
  next.set("ticket", ticketId);
  // A scroll target belongs to the ticket it was opened for.
  next.delete(TICKET_ASK_PARAM);
  next.delete(PROJECT_PANEL_SESSION_PARAM);
  next.delete(PROJECT_PANEL_PERSONA_PARAM);
  next.delete("orchestrator");
  next.delete("agent");
  return `?${next}`;
}

/** The side panel's parameters, which closing it removes. */
const PANEL_PARAMS = [
  "ticket",
  TICKET_ASK_PARAM,
  PROJECT_PANEL_SESSION_PARAM,
  PROJECT_PANEL_PERSONA_PARAM,
  "orchestrator",
  "agent",
  "view",
];

/**
 * The project home's search once its side panel closes, keeping the view's own filters.
 * Closing a ticket shows the Board rather than Home, even if its link named no tab.
 */
export function closedPanelSearch(
  search: URLSearchParams,
  { hasHome }: { hasHome: boolean },
): URLSearchParams {
  const next = new URLSearchParams(search);
  for (const key of PANEL_PARAMS) next.delete(key);
  if (search.has("ticket") && projectHomeView(next, { hasHome }) === "home")
    next.set(PROJECT_TAB_PARAM, PROJECT_BOARD_TAB);
  return next;
}

/** Router state for a link that opens a ticket from another page, so closing it goes back there. */
export const RETURN_ON_TICKET_CLOSE_STATE = { returnOnTicketClose: true } as const;

/** Whether the current page came from a link carrying `RETURN_ON_TICKET_CLOSE_STATE`. */
export function returnsOnTicketClose(state: unknown): boolean {
  return (
    typeof state === "object" &&
    state !== null &&
    (state as Record<string, unknown>).returnOnTicketClose === true
  );
}

/** Navigation state that opens the linked ticket on its own page, as a short link does. */
export const OPEN_TICKET_PAGE_STATE = { openTicketPage: true } as const;

/** Whether the current page came from a link carrying `OPEN_TICKET_PAGE_STATE`. */
export function opensTicketPage(state: unknown): boolean {
  return (
    typeof state === "object" &&
    state !== null &&
    (state as Record<string, unknown>).openTicketPage === true
  );
}

/** The project home's query parameter naming the ticket in its side panel. */
export const PROJECT_PANEL_TICKET_PARAM = "ticket";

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

/**
 * The project segment of a board or orchestrator-panel route under any mount path: the
 * project's ID, or a name in older links. Resolve it with `resolveProjectRef`.
 */
export function projectRefFromHomePath(pathname: string): string | null {
  const match = /\/projects\/([^/]+)(?:\/orchestrator)?\/?$/.exec(pathname);
  if (!match) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return null;
  }
}
