import { attachmentFilename } from "./attachments";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

export type TicketStageColor =
  "gray" | "blue" | "purple" | "pink" | "red" | "orange" | "amber" | "green";
export type TicketStageIconName =
  | "circle-dashed"
  | "circle"
  | "circle-dot"
  | "circle-check"
  | "clipboard-list"
  | "eye"
  | "clock"
  | "pause"
  | "search"
  | "flag"
  | "wrench"
  | "rocket";

/** What finishing in an end stage means: delivered, or dropped. */
export type TicketOutcome = "done" | "cancelled";

export interface TicketStage {
  id: string;
  name: string;
  instructions: string;
  /** An end stage: moving a ticket here finishes it. End stages come after the others. */
  is_complete: boolean;
  /** An end stage's outcome; `null` on other stages, absent on older servers (done). */
  outcome?: TicketOutcome | null;
  color?: TicketStageColor | null;
  icon?: TicketStageIconName | null;
}

/** Whether a ticket finished in *stage* was dropped rather than delivered. */
export function isCancelledStage(stage: TicketStage | undefined): boolean {
  return stage?.is_complete === true && stage.outcome === "cancelled";
}
export interface TicketStages {
  stages: TicketStage[];
  initial_stage_id: string;
  occupied_stage_ids?: string[];
  /** The stage that hands tickets to the Reviewer; `null` without one, absent on older servers. */
  review_stage_id?: string | null;
  /** The project's own pick of that stage; `null` when it uses the default. */
  pinned_review_stage_id?: string | null;
}
export interface TicketStageChanges extends Omit<
  TicketStages,
  "occupied_stage_ids" | "review_stage_id"
> {
  moves: Record<string, string>;
}

const LEGACY_STATUS_LABELS: Record<string, string> = {
  open: "Open",
  planning: "Planning",
  in_progress: "Working",
  review: "Review",
  done: "Done",
};
const DEFAULT_STAGE_IDS = ["open", "in_progress", "review", "done"];
/** Defaults only for label-only projects and servers predating customizable stages. */
export const DEFAULT_TICKET_STAGES: TicketStages = {
  stages: DEFAULT_STAGE_IDS.map((id) => [id, LEGACY_STATUS_LABELS[id]] as const).map(
    ([id, name]) => ({
      id,
      name,
      instructions: "",
      is_complete: id === "done",
    }),
  ),
  initial_stage_id: "open",
};
export interface TicketLabel {
  key: string;
  value?: string | null;
}
export interface TicketOutput {
  type: "pull_request" | "link" | "artifact";
  url: string;
}
export interface ProjectTicket {
  id: string;
  project_id: string;
  title: string;
  description: string;
  stage_id: string;
  labels: TicketLabel[];
  /** Latest linked-agent activity; absent or null means unknown. */
  has_running_agents?: boolean | null;
  /** Authorized linked-agent identities, batched with the ticket page. */
  agents?: {
    agent_name: string;
    harness: string | null;
    /** The project persona the session works as, e.g. "Lead" or "Reviewer". */
    persona?: string | null;
  }[];
  agents_has_more?: boolean;
  /**
   * Approval prompts about this ticket parked on its linked sessions, as raw
   * `response.elicitation_request` events; for people, absent on older servers.
   */
  pending_approvals?: { session_id: string; event: Record<string, unknown> }[];
  /** Linked sessions paused on an approval about other work; absent on older servers. */
  paused_sessions?: string[];
  latest_update: string;
  /**
   * Newest comment by a person or for the human; stage moves and label edits don't
   * replace it. Null when there is none; absent on single-ticket reads and older servers.
   */
  latest_comment?: TicketLatestComment | null;
  comment_count: number;
  /** Who asked for the work: a user ID, or `github:<login>` for an imported PR. */
  requested_by?: string | null;
  /** Who the ticket belongs to: the person it was handed to, else `requested_by`. */
  owner_id?: string | null;
  /**
   * The ticket's short number, shared by every project on the server: 412 is shown
   * "T-412". Absent on older servers; null on a ticket an older server created.
   */
  number?: number | null;
  created_at: number;
  updated_at: number;
  /** The viewer's last-seen activity position; null when never opened. Absent for agents. */
  viewer_seen_position?: number | null;
  /** Human-facing comments by others after the viewer's last-seen position. */
  new_comment_count?: number;
  /** Position of the first new comment, or null when nothing is new. */
  first_new_position?: number | null;
  /** The pinned result while the ticket stays complete; only on single-ticket reads. */
  final_update?: TicketFinalUpdate | null;
  /** Complete without a final update yet; only on single-ticket reads. */
  needs_final_update?: boolean;
  /** Sign-off labels the open ask waits on that the viewer may add; single-ticket reads. */
  sign_offs?: TicketLabel[];
  /** Every sign-off still owed and who may give it; single-ticket reads. */
  pending_sign_offs?: TicketPendingSignOff[];
  /** The viewer's latest answer to an ask in the last day; single-ticket reads. */
  my_answer?: TicketAnswerReceipt | null;
  /** Who the open needs-human ask waits on, routed as in the Inbox; null once answered. */
  waiting_on?: TicketWaitingOn | null;
  /**
   * Board lists: the stall clock when the card can stall (no open ask, no running worker,
   * a watched working stage). It reads as stalled once `after_s` passes since `idle_since`.
   */
  stall?: TicketStall | null;
  /**
   * Board lists: what the ticket waits on instead of stalling. `person`: an open ask;
   * `until`: a `waiting` wake-up (`on` holds its value); `sign_off`: approved work missing
   * the labels in `on`; `land`: approved and verified, waiting its turn to land.
   */
  wait?: {
    kind: "person" | "until" | "sign_off" | "land";
    on: string[];
    /** Unix seconds the wait began: the ask, else the ticket's or its workers' last change. */
    since?: number;
    /** Seconds before the wait reads as too long; null for kinds that never age. */
    after_s?: number | null;
  } | null;
  /** Board lists: a worker at work on the ticket; `since` is null when unknown. */
  working?: { name: string; since: number | null } | null;
  /** Whether the landed commit runs in this server; absent when unknown. Single-ticket reads. */
  ship_status?: TicketShipStatus | null;
}
export interface TicketStall {
  /** Unix seconds the ticket and its workers last changed. */
  idle_since: number;
  /** Seconds idle before the card reads as stalled, for its stage. */
  after_s: number;
}
export interface TicketShipStatus {
  /** `live`: in the running code. `waiting_restart`: landed, but the server hasn't restarted. */
  state: "live" | "waiting_restart";
  sha: string;
  running_commit: string;
}
export interface TicketLatestComment {
  text: string;
  user_id: string | null;
  session_id: string | null;
  /** Written by a person rather than an agent. */
  by_person: boolean;
  position: number;
  created_at: number;
}
export interface TicketWaitingOn {
  reason: string;
  responders: string[];
  /** The person who raised the ask, when a person did; it isn't waiting on them. */
  raised_by_user_id: string | null;
  /** The agent session that raised it, when an agent did. Absent from older servers. */
  raised_by_session_id?: string | null;
  /** Unix seconds when the ask was raised. */
  raised_at?: number | null;
  /** The activity position of the comment that states the question. */
  ask_position?: number | null;
  /** The question, from the asker's comment (up to 500 characters). */
  question?: string | null;
  /** "question" is answered in words; "sign-off" by adding a label. Absent on older servers. */
  ask_kind?: "question" | "sign-off";
}
/**
 * What became of the viewer's latest answer to an ask, from stored delivery state:
 * `waiting` (not handed over yet), `sent` (handed to the asking session or the Lead),
 * `escalated` (no reply in time; the Lead was told) or `replied`.
 */
export interface TicketAnswerReceipt {
  position: number;
  text: string;
  answered_at: number;
  asker_session_id: string | null;
  delivery: "waiting" | "sent" | "escalated" | "replied";
  replied_at: number | null;
  replied_by_session_id: string | null;
  /** The asking session's relay-reported turn status, e.g. "running". */
  asker_status?: string | null;
}
/** A sign-off the ticket still owes, and the people who may give it. */
export interface TicketPendingSignOff {
  key: string;
  approvers: string[];
}
export interface TicketFinalUpdate {
  event_id: string;
  position: number;
  text: string;
  user_id: string | null;
  session_id: string | null;
  created_at: number;
}
export interface TicketEvent {
  id: string;
  ticket_id: string;
  position: number;
  kind: "created" | "updated" | "comment" | "execution" | "output";
  user_id: string | null;
  session_id: string | null;
  agent_id: string | null;
  payload: Record<string, unknown>;
  created_at: number;
}
export interface TicketPage<T> {
  data: T[];
  has_more: boolean;
  last_id: string | null;
  /** Every matching ticket, on a list's first page; absent on later pages and older servers. */
  total?: number;
}
export interface TicketSummary {
  needs_response_count: number;
  is_complete: boolean;
  /** Newest ticket's creation time (epoch seconds); absent on older servers. */
  latest_created_at?: number | null;
  /** Tickets created after the requested `created_after`; present only when it was sent. */
  created_after_count?: number;
}
export interface EventPage {
  data: TicketEvent[];
  has_more: boolean;
  last_position: number;
}
export interface TicketSession {
  session_id: string;
  created_at: number;
  involvement?: string;
}
export type TicketChanges = Partial<
  Pick<ProjectTicket, "title" | "description" | "stage_id" | "labels">
> & {
  comment?: string;
  final?: boolean;
  /** Labels to add or replace by key, applied to the current labels in one server write. */
  add_labels?: TicketLabel[];
  /** Label keys to remove, applied in the same write. */
  remove_labels?: string[];
};

/** The adds and removes that turn *before* into *after*, so concurrent label edits survive. */
export function labelChanges(
  before: TicketLabel[],
  after: TicketLabel[],
): Pick<TicketChanges, "add_labels" | "remove_labels"> {
  const valueOf = (label: TicketLabel) => label.value ?? null;
  const previous = new Map(before.map((label) => [label.key, valueOf(label)]));
  const kept = new Set(after.map((label) => label.key));
  return {
    add_labels: after.filter(
      (label) => !previous.has(label.key) || previous.get(label.key) !== valueOf(label),
    ),
    remove_labels: before.filter((label) => !kept.has(label.key)).map((label) => label.key),
  };
}
export interface TicketComment {
  text: string;
  kind?: "comment" | "execution";
  outputs?: TicketOutput[];
  final?: boolean;
}

function path(projectId: string, ticketId?: string): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/tickets${ticketId ? `/${encodeURIComponent(ticketId)}` : ""}`;
}

async function request<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await authenticatedFetch(url, {
    method,
    ...(body === undefined
      ? {}
      : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as T;
}

export function listTickets(
  projectId: string,
  options: {
    stage_id?: string;
    after?: string;
    limit?: number;
    legacy?: boolean;
    /** Only tickets the viewer requested. */
    mine?: boolean;
  } = {},
) {
  const params = new URLSearchParams({ limit: String(options.limit ?? 50) });
  if (options.stage_id) params.set(options.legacy ? "status" : "stage_id", options.stage_id);
  if (options.after) params.set("after", options.after);
  if (options.mine) params.set("mine", "true");
  return request<TicketPage<ProjectTicket>>(`${path(projectId)}?${params}`).then((page) => ({
    ...page,
    data: page.data.map(normalizeTicket),
  }));
}
/** Where a search word hit a ticket, with a short excerpt; empty for a title hit. */
export interface TicketSearchMatch {
  field: "title" | "description" | "comment" | "label" | "number" | "id";
  snippet: string;
}

export interface TicketSearchPage extends TicketPage<ProjectTicket & { match: TicketSearchMatch }> {
  stages: TicketStage[];
  /** Tickets this page read; a page stops after a bounded number, matched or not. */
  scanned: number;
}

/** Tickets holding every word of *query*, most recently updated first. */
export function searchTickets(
  projectId: string,
  query: string,
  options: { after?: string; limit?: number } = {},
) {
  const params = new URLSearchParams({ q: query, limit: String(options.limit ?? 20) });
  if (options.after) params.set("after", options.after);
  return request<TicketSearchPage>(`${path(projectId)}/search?${params}`).then((page) => ({
    ...page,
    data: page.data.map((ticket) => ({ ...normalizeTicket(ticket), match: ticket.match })),
  }));
}

export function getTicket(projectId: string, ticketId: string) {
  return request<ProjectTicket>(path(projectId, ticketId)).then(normalizeTicket);
}

/** How people write a ticket's number: `T-412`. */
export function ticketNumberLabel(number: number): string {
  return `T-${number}`;
}

/** The number in a ticket reference such as `T-412`, `t412`, `#412` or `412`, else null. */
export function parseTicketNumber(ref: string): number | null {
  const match = /^(?:t-?|#)?([1-9][0-9]{0,14})$/i.exec(ref.trim());
  return match ? Number(match[1]) : null;
}

/** The app path that opens a ticket by its number: `/tickets/T-412`. */
export function ticketNumberPath(number: number): string {
  return `/tickets/${ticketNumberLabel(number)}`;
}

/** Where ticket *number* is, in any project the viewer can read; a 404 otherwise. */
export function findTicketByNumber(number: number) {
  return request<{ id: string; project_id: string; number: number }>(
    `/v1/tickets/numbers/${number}`,
  );
}

/**
 * The Merger's push-prefix report (`sys_ticket_push_prefix`): how much of the
 * integration branch's unpushed range can ship, and the commit that stops it.
 * Only the fields the board reads are typed; the report carries more.
 */
export interface PushPrefix {
  pushable_sha: string | null;
  /** The first commit that can't ship yet, usually a landed ticket not yet Verified. */
  stop: { sha: string; ticket_id: string | null; reason: string } | null;
  /** Verified tickets after the stop, held back by it. */
  blocked_verified_ticket_ids: string[];
  /** Each ticket in the unpushed range; `verified` means it's in a Verified stage. */
  tickets?: { ticket_id: string; verified: boolean }[];
}

// The server's refusals that mean landing can't work on it at all, unlike a passing one
// such as a branch not fetched yet.
const LANDING_UNAVAILABLE = [
  "isn't a worktree of this server's repository",
  "landing branch name is invalid",
  "landing remote name is invalid",
];

/**
 * The project's push-prefix report, or null where the server can't provide one:
 * without the feature (404), or where landing can't work on this server (409).
 */
export async function getPushPrefix(projectId: string): Promise<PushPrefix | null> {
  const response = await authenticatedFetch(`${path(projectId)}/push-prefix`);
  if (response.status === 404) return null;
  if (response.status === 409) {
    const error = await apiErrorFromResponse(response);
    if (LANDING_UNAVAILABLE.some((reason) => error.message.includes(reason))) return null;
    throw error;
  }
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as PushPrefix;
}

/** Live GitHub state and CI for one of a ticket's pull request outputs. */
export interface TicketPullRequestStatus {
  url: string;
  state: "OPEN" | "MERGED" | "CLOSED";
  is_draft: boolean;
  merge_state_status?: string | null;
  checks_supported?: boolean;
  checks: { failing: number; pending: number; total: number; partial?: boolean };
}

/** The ticket's readable pull requests; one GitHub can't read is left out. */
export function getTicketPullRequests(projectId: string, ticketId: string) {
  return request<{ data: TicketPullRequestStatus[] }>(`${path(projectId, ticketId)}/pull-requests`);
}

export function getTicketSummary(projectId: string) {
  return request<TicketSummary>(`${path(projectId)}/summary`);
}

/** Ticket creation for new-ticket badges, skipping the human-request scan. */
export function getTicketCreationSummary(projectId: string, createdAfter?: number) {
  const query = new URLSearchParams({ responses: "false" });
  if (createdAfter !== undefined) query.set("created_after", String(createdAfter));
  return request<Pick<TicketSummary, "latest_created_at" | "created_after_count">>(
    `${path(projectId)}/summary?${query}`,
  );
}

function normalizeTicket(ticket: ProjectTicket & { status?: string }): ProjectTicket {
  const stageId = ticket.stage_id ?? ticket.status;
  if (!stageId) throw new Error("The server returned a ticket without a stage.");
  return { ...ticket, stage_id: stageId };
}

export function getTicketStages(projectId: string, includeUsage = false) {
  return request<TicketStages>(`${path(projectId)}/stages?include_usage=${includeUsage}`);
}

/** A label key the project's tickets use. */
export interface TicketLabelKey {
  key: string;
  /** Its distinct values on unfinished tickets: the lanes grouping by it makes. */
  value_count: number;
}

/**
 * The label keys the project's tickets use, by key; the most used 200 when there are more.
 * Not in production yet: expect to add the server's listing to the production store later.
 */
export function listTicketLabelKeys(projectId: string) {
  return request<{ data: TicketLabelKey[]; has_more: boolean }>(`${path(projectId)}/label-keys`);
}

export function updateTicketStages(projectId: string, body: TicketStageChanges) {
  return request<TicketStages>(`${path(projectId)}/stages`, "PUT", body);
}
export function createTicket(
  projectId: string,
  body: { title: string; description?: string; labels?: TicketLabel[] },
) {
  return request<ProjectTicket>(path(projectId), "POST", body).then(normalizeTicket);
}
export function updateTicket(
  projectId: string,
  ticketId: string,
  body: TicketChanges,
  legacy = false,
) {
  const { stage_id, ...fields } = body;
  return request<ProjectTicket>(
    path(projectId, ticketId),
    "PATCH",
    legacy ? { ...fields, ...(stage_id ? { status: stage_id } : {}) } : body,
  ).then(normalizeTicket);
}
/** Hand a ticket to the project's owner or a shared member; people only. */
export function setTicketOwner(projectId: string, ticketId: string, ownerId: string) {
  return request<ProjectTicket>(`${path(projectId, ticketId)}/owner`, "PUT", {
    owner_id: ownerId,
  }).then(normalizeTicket);
}
export function commentOnTicket(projectId: string, ticketId: string, body: TicketComment) {
  return request<ProjectTicket>(`${path(projectId, ticketId)}/comments`, "POST", body).then(
    normalizeTicket,
  );
}
/** Add attachments without a comment, so they answer no ask and wake no one. */
export function addTicketOutputs(projectId: string, ticketId: string, outputs: TicketOutput[]) {
  return request<ProjectTicket>(`${path(projectId, ticketId)}/outputs`, "POST", { outputs }).then(
    normalizeTicket,
  );
}
/** Re-deliver the viewer's unanswered answer to the session that asked. */
export function nudgeTicket(projectId: string, ticketId: string) {
  return request<{ delivered: boolean; reason?: string }>(
    `${path(projectId, ticketId)}/nudge`,
    "POST",
    {},
  );
}
export function markTicketSeen(projectId: string, ticketId: string, seenPosition: number) {
  return request<{ viewer_seen_position: number }>(
    `${path(projectId, ticketId)}/read-state`,
    "PUT",
    { seen_position: seenPosition },
  );
}
/** Reading activity backwards from this position returns its latest page. */
export const TICKET_LATEST_POSITION = 2 ** 31 - 1;

/**
 * A page of a ticket's activity, oldest first. Forwards it starts after *after*; with
 * *before* it holds the newest events before that position, and `has_more` says older
 * ones remain.
 */
export function listTicketEvents(
  projectId: string,
  ticketId: string,
  after = -1,
  kind?: TicketEvent["kind"],
  before?: number,
) {
  const params = new URLSearchParams({ after: String(after), limit: "50" });
  if (kind) params.set("kind", kind);
  if (before !== undefined) params.set("before", String(before));
  return request<EventPage>(`${path(projectId, ticketId)}/events?${params}`);
}
/** A summary of a ticket's history, shown only to the person who asked for it. */
export interface TicketHistorySummary {
  object: "project.ticket.summary";
  /** Whether this server has a model for summaries. */
  available: boolean;
  summary: {
    text: string;
    through_position: number;
    generated_at: number;
    model: string;
    cached: boolean;
  } | null;
  /** Activity followed the summary. */
  stale: boolean;
}
export function getTicketHistorySummary(projectId: string, ticketId: string) {
  return request<TicketHistorySummary>(`${path(projectId, ticketId)}/summary`);
}
export function summarizeTicketHistory(projectId: string, ticketId: string) {
  return request<TicketHistorySummary>(`${path(projectId, ticketId)}/summary`, "POST");
}
export function listTicketSessions(projectId: string, ticketId: string, after?: string) {
  const params = new URLSearchParams({ limit: "50" });
  if (after) params.set("after", after);
  return request<TicketPage<TicketSession>>(`${path(projectId, ticketId)}/sessions?${params}`);
}

export function setTicketSessionInvolvement(
  projectId: string,
  ticketId: string,
  sessionId: string,
  involvement: string,
) {
  return request<ProjectTicket>(`${path(projectId, ticketId)}/sessions`, "POST", {
    session_id: sessionId,
    action: "attach",
    involvement,
  }).then(normalizeTicket);
}

export function listRelatedTickets(projectId: string, ticketId: string, after?: string) {
  const params = new URLSearchParams({ limit: "50" });
  if (after) params.set("after", after);
  return request<TicketPage<ProjectTicket>>(`${path(projectId, ticketId)}/related?${params}`).then(
    (page) => ({
      ...page,
      data: page.data.map(normalizeTicket),
    }),
  );
}

export function linkRelatedTicket(
  projectId: string,
  ticketId: string,
  relatedTicketId: string,
  action: "attach" | "remove",
) {
  return request<ProjectTicket>(`${path(projectId, ticketId)}/related`, "POST", {
    related_ticket_id: relatedTicketId,
    action,
  }).then(normalizeTicket);
}

/** PRs are output events, not mutable associations; preserve all events in activity. */
export function ticketOutputs(events: TicketEvent[]): TicketOutput[] {
  const outputs = new Map<string, TicketOutput>();
  for (const { kind, payload } of events) {
    if (kind !== "output" || typeof payload.url !== "string") continue;
    if (payload.type === "artifact") {
      if (!PROJECT_FILE_PATH.test(payload.url)) continue;
    } else if (payload.type !== "pull_request" && payload.type !== "link") continue;
    else if (!/^https?:\/\//i.test(payload.url)) continue;
    const output: TicketOutput = { type: payload.type, url: payload.url };
    outputs.set(`${output.type}:${output.url}`, output);
  }
  return [...outputs.values()];
}

/**
 * Whether loaded activity reaches *position*: the whole history is loaded, or the loaded
 * events extend to it. Loaded newest first (`loadsOlder`), the oldest event must be at or
 * before it; loaded oldest first, the newest must be at or after it.
 */
export function activityCovers(
  events: readonly TicketEvent[],
  complete: boolean,
  position: number,
  loadsOlder = true,
): boolean {
  if (complete) return true;
  if (events.length === 0) return false;
  return loadsOlder
    ? events[0].position <= position
    : events[events.length - 1].position >= position;
}

/** The current response contact is the session that raised the unresolved label. */
export function ticketResponseSession(
  ticket: Pick<ProjectTicket, "labels" | "updated_at">,
  events: readonly TicketEvent[],
  complete: boolean,
): string | null {
  const current = ticket.labels.find((label) => label.key === "needs-human");
  if (!current || !complete || events[0]?.position !== 0) return null;
  if ((events.at(-1)?.created_at ?? 0) < ticket.updated_at) return null;
  let active: TicketLabel | undefined;
  let requester: string | null = null;
  for (const event of events) {
    const changes = event.payload.changes as { labels?: unknown } | undefined;
    const labels =
      event.kind === "created"
        ? event.payload.labels
        : event.kind === "updated"
          ? changes?.labels
          : undefined;
    if (!Array.isArray(labels)) continue;
    const next = labels.find((label): label is TicketLabel => label?.key === "needs-human");
    if (!next) requester = null;
    else if (!active) requester = event.session_id;
    active = next;
  }
  return active && (active.value ?? "") === (current.value ?? "") ? requester : null;
}

/** Snapshots retain the stage's name, meaning and appearance even after removal. */
export function ticketEventStage(event: TicketEvent): TicketStage | null {
  const snapshot = event.payload.stage as Partial<TicketStage> | undefined;
  if (snapshot && typeof snapshot.id === "string" && typeof snapshot.name === "string")
    return {
      id: snapshot.id,
      name: snapshot.name,
      instructions: "",
      is_complete: snapshot.is_complete === true,
      outcome: snapshot.outcome,
      color: snapshot.color,
      icon: snapshot.icon,
    };
  const changes = event.payload.changes as { stage_id?: unknown; status?: unknown } | undefined;
  if (typeof changes?.stage_id === "string")
    return { id: changes.stage_id, name: changes.stage_id, instructions: "", is_complete: false };
  if (typeof changes?.status === "string" && LEGACY_STATUS_LABELS[changes.status])
    return {
      id: changes.status,
      name: LEGACY_STATUS_LABELS[changes.status],
      instructions: "",
      is_complete: changes.status === "done",
    };
  return null;
}

export interface TicketImage {
  id: string;
  filename: string;
  url: string;
  /** The stored type, e.g. ``"image/png"`` or ``"video/mp4"``; missing from older servers. */
  content_type?: string;
}

/** Upload a pasted, dropped or picked image or video for a ticket comment or description. */
export async function uploadTicketImage(projectId: string, file: File): Promise<TicketImage> {
  const form = new FormData();
  form.append("file", file, attachmentFilename(file));
  const response = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/ticket-attachments`,
    { method: "POST", body: form },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as TicketImage;
}

/** Content path of a project file, the form an `artifact` ticket output stores. */
export const PROJECT_FILE_PATH = /^\/v1\/projects\/([0-9a-f]{32})\/files\/([0-9a-f]{32})\/content$/;

export interface ProjectFile {
  id: string;
  filename: string;
  title: string;
  bytes: number;
  content_type: string | null;
  created_at: number;
  /** `link` is a saved link to something kept elsewhere, such as a shared doc. */
  kind: "artifact" | "link" | "ticket_attachment";
  ticket_id: string | null;
  url: string;
  /** A saved link's address; null for files, absent on older servers. */
  link_url?: string | null;
  /** Unix seconds of the last change; absent on older servers. */
  updated_at?: number;
  /** In the project's Files rather than only on its ticket; absent on older servers. */
  in_project?: boolean;
  /** Its folder in the project's Files ("" is the top level), or null when ticket-only. */
  folder?: string | null;
}

function projectFilesPath(projectId: string, rest = ""): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/files${rest}`;
}

export async function listProjectFiles(projectId: string): Promise<ProjectFile[]> {
  const response = await authenticatedFetch(projectFilesPath(projectId));
  if (!response.ok) throw await apiErrorFromResponse(response);
  return ((await response.json()) as { data: ProjectFile[] }).data;
}

/** The project's Files: every file in it, and every folder, including empty ones. */
export interface ProjectFileLibrary {
  files: ProjectFile[];
  folders: string[];
}

export async function listProjectLibrary(projectId: string): Promise<ProjectFileLibrary> {
  const response = await authenticatedFetch(projectFilesPath(projectId, "?scope=project"));
  if (!response.ok) throw await apiErrorFromResponse(response);
  const body = (await response.json()) as { data: ProjectFile[]; folders?: string[] };
  return { files: body.data, folders: body.folders ?? [] };
}

/** Upload a file into a folder of the project's Files ("" is the top level). */
export async function uploadProjectFile(
  projectId: string,
  file: File,
  folder: string,
): Promise<ProjectFile> {
  const form = new FormData();
  form.append("file", file);
  form.append("folder", folder);
  const response = await authenticatedFetch(projectFilesPath(projectId), {
    method: "POST",
    body: form,
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as ProjectFile;
}

/** Save a link to something kept elsewhere into a folder of the project's Files. */
export function saveProjectLink(
  projectId: string,
  link: { url: string; title?: string; folder?: string; ticket_id?: string },
): Promise<ProjectFile> {
  return sendJson(projectFilesPath(projectId, "/links"), "POST", link);
}

/** Move, rename or retitle a file; `in_project: false` returns a ticket's file to its ticket. */
export interface ProjectFileChange {
  folder?: string;
  in_project?: boolean;
  title?: string;
  filename?: string;
}

async function sendJson<T>(url: string, method: string, body: unknown): Promise<T> {
  const response = await authenticatedFetch(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as T;
}

export function updateProjectFile(
  projectId: string,
  fileId: string,
  change: ProjectFileChange,
): Promise<ProjectFile> {
  return sendJson(projectFilesPath(projectId, `/${encodeURIComponent(fileId)}`), "PATCH", change);
}

export async function deleteProjectFile(projectId: string, fileId: string): Promise<void> {
  const response = await authenticatedFetch(
    projectFilesPath(projectId, `/${encodeURIComponent(fileId)}`),
    { method: "DELETE" },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
}

/** Add a folder (and its parents); returns the path as stored, matching existing case. */
export async function createProjectFolder(projectId: string, folder: string): Promise<string> {
  const result = await sendJson<{ path: string }>(projectFilesPath(projectId, "/folders"), "POST", {
    path: folder,
  });
  return result.path;
}

/** Rename or move a folder with everything in it. */
export async function renameProjectFolder(
  projectId: string,
  folder: string,
  newPath: string,
): Promise<string> {
  const result = await sendJson<{ path: string }>(
    projectFilesPath(projectId, "/folders"),
    "PATCH",
    { path: folder, new_path: newPath },
  );
  return result.path;
}

/** Delete an empty folder; the server refuses one that still holds files. */
export async function deleteProjectFolder(projectId: string, folder: string): Promise<void> {
  const response = await authenticatedFetch(
    projectFilesPath(projectId, `/folders?path=${encodeURIComponent(folder)}`),
    { method: "DELETE" },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
}

/** Whether *url* is one of this app's file paths, which have file details to read. */
export function isProjectFilePath(url: string): boolean {
  return url.startsWith("/v1/");
}

export async function getProjectFile(contentPath: string): Promise<ProjectFile> {
  // Anything else, such as a pull request's URL, would be fetched cross-origin.
  if (!isProjectFilePath(contentPath)) throw new Error("Not a project file");
  const response = await authenticatedFetch(contentPath.replace(/\/content$/, ""));
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as ProjectFile;
}

// Blob URLs share the app's origin, so only types that cannot run script open inline.
const INLINE_FILE_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/gif",
  "image/webp",
  "application/pdf",
  "text/plain",
  "video/mp4",
  "video/webm",
]);

/** Dispatched on `window` to open a project file in the project page's viewer. */
export const OPEN_PROJECT_FILE_EVENT = "omnigent:open-project-file";

/** Open a project file in the project page's viewer, else preview or download it. */
export async function openProjectFile(contentPath: string, filename: string): Promise<void> {
  const openRequest = new CustomEvent(OPEN_PROJECT_FILE_EVENT, {
    cancelable: true,
    detail: { contentPath },
  });
  if (!window.dispatchEvent(openRequest)) return;
  const response = await authenticatedFetch(contentPath);
  if (!response.ok) throw await apiErrorFromResponse(response);
  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  const type = blob.type.split(";", 1)[0].trim().toLowerCase();
  if (INLINE_FILE_TYPES.has(type)) {
    window.open(objectUrl, "_blank", "noopener");
  } else {
    const anchor = document.createElement("a");
    anchor.href = objectUrl;
    anchor.download = filename;
    anchor.click();
  }
  setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
}

/** A ticket requester for display: GitHub authors as `@login (GitHub PR)`, the viewer as "you". */
export function requesterLabel(
  requestedBy: string | null | undefined,
  viewer: string | null,
): string | null {
  if (!requestedBy) return null;
  if (requestedBy.startsWith("github:")) return `@${requestedBy.slice(7)} (GitHub PR)`;
  // An agent in another shared project filed it; the description names the project.
  if (requestedBy.startsWith("project:")) return "another project (agent)";
  return requestedBy === viewer ? "you" : requestedBy;
}
