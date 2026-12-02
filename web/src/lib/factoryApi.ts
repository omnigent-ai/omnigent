// Typed client for Factory's board routes (`omnigent/factory/module.py`,
// `ticket_routes.py`): a project's stages, tickets, their activity and linked
// sessions, read markers and the Inbox. Every route answers 404 while Factory is
// off for the caller or the project, so callers make none of these requests
// until `useFactoryProject` (or, for the Inbox, the `factory` feature) says so.
// The types name only the fields the UI reads.

import { authenticatedFetch } from "./identity";
import { LEVEL_EDIT, LEVEL_OWNER } from "./permissionsApi";
import { ApiError, apiErrorFromResponse } from "./sessionsApi";

const LEVEL_MANAGE = 3;

/**
 * Whether the caller's `permission_level` may file, edit, comment on and move tickets:
 * Editor or more. Named, not compared, since level values aren't ordered by rank.
 */
export function canEditBoard(level: number): boolean {
  return level === LEVEL_EDIT || level === LEVEL_MANAGE || level === LEVEL_OWNER;
}

export interface FactoryStage {
  id: string;
  name: string;
}

/** `GET /v1/projects/{id}/factory`: the settings, as the caller's level sees them. */
export interface FactorySettings {
  stages: { stages: FactoryStage[] };
  permission_level: number;
}

export interface TicketLabel {
  key: string;
  value: string;
}

/** The open ask on a ticket: why it waits on a person, and its question. */
export interface TicketAsk {
  reason: string;
  question: string | null;
}

export interface Ticket {
  id: string;
  title: string;
  description: string;
  stage_id: string;
  labels: TicketLabel[];
  latest_update: string | null;
  requested_by: string | null;
  comment_count: number;
  last_position: number;
  updated_at: number;
  /** Present on single-ticket reads and writes. */
  ask?: TicketAsk | null;
}

export interface TicketEvent {
  id: string;
  kind: string;
  user_id: string | null;
  session_id: string | null;
  payload: Record<string, unknown>;
  created_at: number;
}

export interface TicketSession {
  session_id: string;
  involvement: string | null;
}

export interface TicketReadState {
  ticket_id: string;
  unread: boolean;
}

export interface StageCount {
  id: string;
  count: number;
  more: boolean;
}

/** One Inbox entry: an open ask routed to the caller, or a comment that cc'd them. */
export interface TicketRequest {
  project_id: string;
  project_name: string;
  ticket_id: string;
  title: string;
  reason: "ask" | "cc";
  position: number;
  raised_at: number;
  raised_by: string | null;
}

export interface Page<T> {
  data: T[];
  next_cursor: string | null;
}

export interface TicketRequestPage extends Page<TicketRequest> {
  /** Some board had more open asks than its row keeps. */
  asks_more: boolean;
}

export interface TicketEdit {
  title?: string;
  description?: string;
  stage_id?: string;
}

/** Query keys: a project's board, and each ticket with its activity, refresh as a whole. */
export const factoryKeys = {
  settings: (projectId: string) => ["factory", projectId, "settings"] as const,
  board: (projectId: string) => ["factory", projectId, "board"] as const,
  ticket: (projectId: string, ticketId: string) =>
    ["factory", projectId, "ticket", ticketId] as const,
  requests: ["factory-requests"] as const,
};

/** A refused write, said plainly: the server stays the judge of who may do what. */
export function writeErrorMessage(error: unknown): string {
  const message = error instanceof Error ? error.message : "Something went wrong";
  if (error instanceof ApiError && error.status === 403) return `You can't do this: ${message}`;
  if (error instanceof ApiError && error.status === 409) return `Not saved: ${message}`;
  return message;
}

const PAGE = 50;

function projectPath(projectId: string, rest = ""): string {
  return `/v1/projects/${encodeURIComponent(projectId)}${rest}`;
}

function ticketPath(projectId: string, ticketId: string, rest = ""): string {
  return projectPath(projectId, `/tickets/${encodeURIComponent(ticketId)}${rest}`);
}

function query(params: Record<string, string | number | null | undefined>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined) search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await authenticatedFetch(path, init);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as T;
}

function send<T>(path: string, method: string, body: unknown): Promise<T> {
  return request<T>(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function getFactorySettings(projectId: string): Promise<FactorySettings> {
  return request(projectPath(projectId, "/factory"));
}

export function getTicketSummary(projectId: string): Promise<{ stages: StageCount[] }> {
  return request(projectPath(projectId, "/tickets/summary"));
}

/** One page of a stage's tickets, newest first. */
export function listTickets(
  projectId: string,
  stageId: string,
  after: string | null,
): Promise<Page<Ticket>> {
  return request(
    projectPath(projectId, `/tickets${query({ stage_id: stageId, after, limit: PAGE })}`),
  );
}

/** Which of the same page of a stage's tickets have activity the caller hasn't read. */
export function getReadState(
  projectId: string,
  stageId: string,
  after: string | null,
): Promise<Page<TicketReadState>> {
  return request(
    projectPath(projectId, `/read-state${query({ stage_id: stageId, after, limit: PAGE })}`),
  );
}

/** Tickets whose title or description holds every word of *q*, newest first. */
export function searchTickets(
  projectId: string,
  q: string,
  after: string | null,
): Promise<Page<Ticket>> {
  return request(projectPath(projectId, `/tickets/search${query({ q, after })}`));
}

export function getTicket(projectId: string, ticketId: string): Promise<Ticket> {
  return request(ticketPath(projectId, ticketId));
}

/** One page of a ticket's activity, oldest first. */
export function listTicketEvents(
  projectId: string,
  ticketId: string,
  after: string | null,
): Promise<Page<TicketEvent>> {
  return request(ticketPath(projectId, ticketId, `/events${query({ after, limit: PAGE })}`));
}

export function listTicketSessions(
  projectId: string,
  ticketId: string,
): Promise<Page<TicketSession>> {
  return request(ticketPath(projectId, ticketId, `/sessions${query({ limit: PAGE })}`));
}

/** File a ticket in the project's first stage. */
export function createTicket(
  projectId: string,
  ticket: { title: string; description: string },
): Promise<Ticket> {
  return send(projectPath(projectId, "/tickets"), "POST", ticket);
}

/** Edit or move a ticket (Editor). */
export function updateTicket(
  projectId: string,
  ticketId: string,
  edit: TicketEdit,
): Promise<Ticket> {
  return send(ticketPath(projectId, ticketId), "PATCH", edit);
}

export function commentOnTicket(
  projectId: string,
  ticketId: string,
  text: string,
): Promise<{ ticket: Ticket; comment: TicketEvent }> {
  return send(ticketPath(projectId, ticketId, "/comments"), "POST", { text });
}

/** Record that the caller has read *ticketId* up to *position*. */
export function markTicketSeen(
  projectId: string,
  ticketId: string,
  position: number,
): Promise<{ ticket_id: string; seen_position: number }> {
  return send(ticketPath(projectId, ticketId, "/seen"), "POST", { position });
}

/** The caller's Inbox: open asks routed to them and unread cc's, newest first. */
export function listTicketRequests(after: string | null): Promise<TicketRequestPage> {
  return request(`/v1/factory/requests${query({ after })}`);
}
