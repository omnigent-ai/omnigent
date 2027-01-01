// Typed client for Factory board routes. Callers must pass the server feature and project gates.

import { toast } from "sonner";
import { type AuthenticatedRequestInit, authenticatedFetch } from "./identity";
import { managerSetupFetch } from "./managerRouting";
import { getApiBasePath, withBasePath } from "./basePath";
import { getOmnigentServerIdentity } from "./host";
import { formatSessionCostUsd } from "./formatCost";
import { grantCovers, LEVEL_EDIT, LEVEL_MANAGE } from "./permissionsApi";
import { ApiError, apiErrorFromResponse } from "./sessionsApi";
import type { Comment } from "@/hooks/useComments";
import { observeFactoryRoleResource } from "./factoryRoleAccess";
import { partitionProposals } from "./mandateProposals";

/**
 * Whether the caller's `permission_level` may file, edit, comment on and move tickets:
 * Editors and Managers, including the project owner, may edit the board.
 */
export function canEditBoard(level: number): boolean {
  // Ranked, so a Comment grant (raw value 5) does not count as edit.
  return grantCovers(level, LEVEL_EDIT);
}

/** An end stage's outcome: done counts as delivered, cancelled is finished without delivering. */
export type StageOutcome = "done" | "cancelled";

export interface FactoryStage {
  id: string;
  name: string;
  instructions?: string;
  color?: string | null;
  icon?: string | null;
  /** An end stage, which finishes a ticket. Older servers mark only the last stage. */
  is_complete?: boolean;
  /** An end stage's outcome, null on active stages; servers without end stages omit it. */
  outcome?: StageOutcome | null;
}

/** `PUT /v1/projects/{id}/factory/stages`: the new stages, and where removed stages' tickets go. */
export interface StageEdit {
  stages: FactoryStage[];
  moves: Record<string, string>;
}

export interface ApprovalLabelFilter {
  key: string;
  value?: string | null;
  exclude?: boolean;
}

/** Filters within a condition must all match. */
export interface ApprovalCondition {
  stages?: string[];
  no_kind?: boolean;
  kinds: string[];
  risk: boolean | null;
  labels?: ApprovalLabelFilter[];
  requester: "any" | "owner" | "non_owner" | "external";
}
export interface Approvers {
  roles: ("owner" | "manager" | "editor")[];
  members: string[];
  revision?: string;
}

export const approverRoles = { owner: "Project owner", manager: "Managers", editor: "Editors" };

export function approverNames({ roles, members }: Approvers) {
  return [...roles.map((role) => approverRoles[role]), ...members.map((id) => "@" + id)];
}

export function describeApprovers(approvers: Approvers) {
  return approverNames(approvers).join(", ");
}

export interface ApprovalRule {
  /** Deprecated format-2 display flags; remove in 0.30.0. */
  enabled?: boolean;
  required?: boolean;
  approvers?: Approvers;
  id: string;
  name: string;
  ask_at?: "start" | "completion";
  when: ApprovalCondition[];
}
export interface FactoryWorkRules {
  approvals?: ApprovalRule[];
  format: number;
  kinds: {
    id: string;
    name: string;
    start?: { instructions?: string };
  }[];
}

/** `GET /v1/projects/{id}/factory`: the settings, as the caller's level sees them. */
export interface FactorySettings {
  /** Completion identity from the same normalized stage settings as the final-result read. */
  stage_settings_fingerprint?: string;
  enabled: boolean;
  /** Older servers omit this: beta views must wait for explicit availability. */
  beta_available?: boolean;
  /** Whether a new Slack connection is available for this project; older servers omit it. */
  slack_connection_available?: boolean;
  /** Whether a non-owner caller has creator controls (a Manager on a team project).
   * Can be false for the owner during a degraded read; older servers omit it. */
  creator_controls?: boolean;
  /** Explicit deployment opt-in after all ticket writers preserve independent owners. */
  ticket_owner_handoffs?: boolean;
  mandate: string;
  stages: { stages: FactoryStage[] };
  /** The stage whose tickets go to the project's Reviewer, the owner's choice or a default. */
  review_stage?: string | null;
  permission_level: number;
  work_rules?: FactoryWorkRules | null;
  work_rules_fingerprint?: string;
  software_template?: FactoryWorkRules;
  approval_delegation?: boolean;
  approval_label_filters?: boolean;
  approval_limits?: { ordinary: number; confirmation_id: string };
  kind_limit_reached?: boolean;
  kind_slots_available?: number;
  /** Invalid stored configuration; omitted by older servers and when rules are valid. */
  work_rules_error?: string;
  /** Returned only to the project owner; absence does not mean no readers. */
  board_readers?: string[];
  /** Returned only to the project owner; null or omitted when no Home space is linked. */
  home_space_id?: string | null;
  /** The Space the Lead built for Home, offered to the owner; owner only, and older servers omit it. */
  home_space_suggestion_id?: string | null;
  /** Whether the owner hid the Home space suggestion for good; owner only, and older servers omit it. */
  home_space_suggestion_dismissed?: boolean;
  /** Whether this server offers indexed ticket filters; older servers omit it. */
  ticket_filters?: boolean;
  ticket_action_filters?: { needs: string[]; unknown_counts: boolean };
  /**
   * The indexed groups the server can safely page and compare exactly.
   * Older servers omit it.
   */
  ticket_filter_groups?: string[];
  /**
   * Most helper sessions a role is asked to run at once, from 1 to 1000; 10 until set.
   * Returned only for a project with Factory on, and omitted by older servers.
   */
  max_concurrent_helpers?: number;
}

/** What the board can split its stage columns into lanes by. */
export type TicketGroup = "owner" | "kind";

export interface FactorySessionDefaults {
  host_type: string | null;
  host_id: string | null;
  host_name: string | null;
  workspace: string | null;
  use_worktree: boolean | null;
  base_branch: string | null;
  agent_id: string | null;
  agent_name: string | null;
  /** The agent's harness, so its model and effort choices show without listing it. */
  harness?: string | null;
  model: string | null;
  effort: string | null;
  can_edit: ("model" | "effort")[];
  unavailable: Record<string, string>;
}

export function getFactorySessionDefaults(projectId: string): Promise<FactorySessionDefaults> {
  return request(projectPath(projectId, "/factory/session-defaults"));
}

export type IdentityPlacementChoice =
  { from: "project" } | { from: "identity"; identity_id: string };

export type IdentityAgentChoice = IdentityPlacementChoice | { from: "server"; agent_id: string };

export interface IdentityPlacementValues {
  host_id: string | null;
  workspace: string | null;
  use_worktree: boolean | null;
  base_branch: string | null;
  agent_id: string | null;
}

export interface IdentityPlacementView {
  host_name: string | null;
  host_id: string | null;
  workspace: string | null;
  use_worktree: boolean | null;
  base_branch: string | null;
  agent_name: string | null;
  agent_next_after: string | null;
  identity_next_after: string | null;
  expected: IdentityPlacementValues;
  unavailable: Record<string, string>;
  can_edit: ("placement" | "agent")[];
  choices: {
    placement: {
      choice: IdentityPlacementChoice;
      label: string;
      host_name: string | null;
      workspace: string | null;
      online: boolean | null;
      unavailable?: string;
    }[];
    agent: { choice: IdentityAgentChoice; label: string }[];
  };
}

export function getIdentityPlacement(
  projectId: string,
  identityId: string,
  agentAfter?: string,
  identityAfter?: string,
): Promise<IdentityPlacementView> {
  const search = new URLSearchParams();
  if (agentAfter) search.set("agent_after", agentAfter);
  if (identityAfter) search.set("identity_after", identityAfter);
  return request(
    projectPath(projectId, `/factory/identities/${encodeURIComponent(identityId)}/placement`) +
      (search.size ? `?${search}` : ""),
  );
}

export function updateIdentityPlacement(
  projectId: string,
  identityId: string,
  body: {
    placement?: IdentityPlacementChoice;
    agent?: IdentityAgentChoice;
    expected: IdentityPlacementValues;
  },
): Promise<IdentityPlacementValues> {
  return send(
    projectPath(projectId, `/factory/identities/${encodeURIComponent(identityId)}/placement`),
    "PUT",
    body,
  );
}

export function updateFactorySessionDefaults(
  projectId: string,
  body: {
    model?: string | null;
    effort?: string | null;
    expected: { model: string | null; effort: string | null };
  },
): Promise<{ model: string | null; effort: string | null }> {
  return send(projectPath(projectId, "/factory/session-defaults"), "PATCH", body);
}

const TICKET_GROUPS: readonly TicketGroup[] = ["owner", "kind"];

/**
 * The groupings the board may offer: only those the server lists as compared exactly, since
 * an inexact comparison (of owner ids, say) would merge distinct values into one lane. A
 * server without the list offers none.
 */
export function ticketGroupings(settings: FactorySettings): TicketGroup[] {
  if (settings.ticket_filters !== true) return [];
  const exact = settings.ticket_filter_groups ?? [];
  return TICKET_GROUPS.filter((group) => exact.includes(group));
}

/** Approximate project spend, in integer millionths of a US dollar, by UTC epoch day. */
export interface FactorySpend {
  unit: "micro_usd";
  first_day: number;
  last_day: number;
  by_day: { day: number; micros: number }[];
  total_micros: number;
  approximate: boolean;
  approximation_reasons: string[];
}

/** Display the beta API's integer millionths of a US dollar. */
export function formatMicroUsd(micros: number): string {
  return formatSessionCostUsd(micros / 1_000_000);
}

/** Display an API epoch day as an ISO date, independent of the viewer's time zone. */
export function formatUtcDay(day: number): string {
  return new Date(day * 86_400_000).toISOString().slice(0, 10);
}

export interface TicketLabel {
  key: string;
  value: string;
  /** On a role assignee, as reads show it: the role's id, and whether it's retired or removed. */
  identity_id?: string;
  retired?: boolean;
  removed?: boolean;
}

/** The open ask on a ticket: why it waits on a person, who it's routed to, and its question. */
export interface TicketAsk {
  /** `question`, or the sign-off it waits on. */
  reason: string;
  question: string | null;
  options?: string[];
  /** The people the server routed it to. */
  responders?: string[];
  /** People who can settle a Technical review ask; older servers omit it. */
  deciders?: string[];
  /** Where its `ask` event sits in the ticket's activity. */
  position?: number | null;
  raised_at?: number | null;
  /** The person who raised it; null when an agent did. */
  raised_by_user_id?: string | null;
  raised_by_session_id?: string | null;
}

/** Viewer-specific, recorded facts returned with a Factory ticket list row. */
export interface TicketCardStatus {
  observed_at: number;
  /** Client receipt time in milliseconds, renewed only by a successful list read. */
  receivedAt?: number;
  wait: {
    kind: "person" | "sign_off" | "until" | "unknown";
    reason: string | null;
    responders: string[];
    raised_at: number | null;
    until: number | null;
  } | null;
  agents:
    | {
        session_id: string;
        name: string | null;
        /** The role the session is the current session of; older servers leave it out. */
        identity_id?: string | null;
        /** Hidden from the viewer, unlike a session with no name; older servers leave it out. */
        redacted?: boolean;
        state: string;
        last_update: number | null;
        raised_ask: boolean;
        /** Session state, not permission to submit an answer. */ can_respond: boolean;
      }[]
    | null;
  agents_total: number | null;
  agents_total_capped: boolean | null;
  /** The stall clock the board scanner reads, or null when the card can't stall; older servers omit it. */
  stall?: { idle_since: number; after_s: number } | null;
}

export interface Ticket {
  /** Older servers omit it: 0 none, 1 Urgent, 2 High, 3 Medium, 4 Low. */
  priority?: number;
  id: string;
  /** Optional display number; older servers omit it. */
  number?: number | null;
  title: string;
  description: string;
  stage_id: string;
  labels: TicketLabel[];
  latest_update: string | null;
  requested_by: string | null;
  /** Recorded responsibility, independent of requester; older servers omit it. */
  owner_id?: string | null;
  comment_count: number;
  last_position: number;
  updated_at: number;
  /** The tickets this one lists as related, by id. */
  related_ids?: string[];
  /** Present on current list responses and single-ticket reads and writes. */
  ask?: TicketAsk | null;
  /** Omitted by older servers. */
  card_status?: TicketCardStatus | null;
  /** Single-ticket reads and writes: when it entered its end stages, or null if unrecorded. */
  completed_at?: number | null;
}

/** Where the search matched, with server-truncated context for description hits. */
export interface TicketSearchMatch {
  field: "title" | "description" | "number";
  snippet: string;
}

export interface TicketSearchResult extends Ticket {
  match: TicketSearchMatch;
}

export interface TicketEvent {
  id: string;
  position: number;
  kind: string;
  user_id: string | null;
  session_id: string | null;
  /** Set only for automatic entries the board writes; their user id is the owner's. */
  system?: boolean;
  payload: Record<string, unknown>;
  created_at: number;
}

export interface TicketSession {
  session_id: string;
  involvement: string | null;
}

/**
 * One linked pull request's state as the viewer saw it: read when the ticket opens (reusing
 * one from the last minute), when its page's links change, and when a chat over it closes. The
 * server may answer with its own read from the last minute, or five without a GitHub account.
 */
export interface TicketPullRequestStatus {
  url: string;
  availability?: "available";
  state: "OPEN" | "CLOSED" | "MERGED";
  is_draft: boolean;
  merge_state_status: string | null;
  /** False when GitHub wouldn't show the head commit's checks. */
  checks_supported?: boolean;
  checks: { failing: number; pending: number; total: number; partial?: boolean };
  /** Public GitLab head pipeline; null means no pipeline summary was available. */
  pipeline?: { status: string } | null;
}

export type TicketPullRequestRead =
  | TicketPullRequestStatus
  | {
      url: string;
      availability: "unavailable";
      reason: "unsupported_host" | "inaccessible" | "rate_limited" | "timeout" | "provider_error";
    };

/** Read markers retained independently of disposable ticket pages, indexed by source cursor. */
export type TicketReadPages = Record<string, TicketReadState[]>;

/** The latest seen position the server acknowledged for each ticket the viewer read. */
export type TicketSeenAcknowledgements = Record<string, number>;

export interface TicketReadState {
  ticket_id: string;
  last_position: number;
  seen_position: number | null;
  unread: boolean;
}

export interface TicketCount {
  count: number | null;
  more: boolean;
  complete?: boolean;
}

export interface StageCount extends TicketCount {
  id: string;
}

export interface TicketActions {
  needs?: "you" | "input";
  owner?: string | readonly string[];
  /** Stage lists only; kind counts use group=kind and value instead. */
  kind?: string;
  priority?: readonly number[];
  onUnsupportedOwnerFilter?: () => void;
}

function ownerFiltered<T>(value: T, actions: TicketActions): T {
  const owners = [...new Set(Array.isArray(actions.owner) ? actions.owner : [])];
  const applied = (value as { applied_owners?: unknown }).applied_owners;
  if (
    owners.length > 1 &&
    (!Array.isArray(applied) ||
      applied.length !== owners.length ||
      owners.some((owner) => !applied.includes(owner)))
  ) {
    actions.onUnsupportedOwnerFilter?.();
    throw new ApiError("This server can filter by one owner at a time.", 409, null);
  }
  if (actions.priority !== undefined) {
    const levels = [...new Set(actions.priority)];
    const echo = (value as { applied_priorities?: unknown }).applied_priorities;
    if (
      !Array.isArray(echo) ||
      echo.length !== levels.length ||
      levels.some((level) => !echo.includes(level))
    )
      throw new ApiError("This server can't filter tickets by Priority.", 409, null);
  }
  return value;
}

function actionParams(actions: TicketActions) {
  return {
    needs: actions.needs,
    priority: actions.priority?.map(String),
    ...(actions.owner !== undefined ? { owner: actions.owner } : {}),
  };
}

/** Unknown cells make an aggregate unknown; capped cells keep their continuation mark. */
export function sumTicketCounts(counts: readonly TicketCount[]): TicketCount {
  return {
    count: counts.some((cell) => cell.count === null)
      ? null
      : counts.reduce((sum, cell) => sum + (cell.count ?? 0), 0),
    more: counts.some((cell) => cell.more),
  };
}

/** One lane of a grouping: the tickets holding `value` exactly, or, if `no_value`, none. */
export interface TicketGroupLane {
  /** Empty only for the `no_value` lane. */
  value: string;
  no_value?: boolean;
  /** Display text only; lane identity and requests always use value. */
  label?: string;
}

/** `GET …/tickets/lanes`: one page of a grouping's lanes; the `no_value` lane ends the last. */
export interface TicketGroupLanePage {
  group: TicketGroup;
  lanes: TicketGroupLane[];
  has_more: boolean;
  next_cursor: string | null;
}

/** `GET …/tickets/counts`: each lane's tickets in every stage, capped as `more`. */
export interface TicketGroupCounts {
  group: TicketGroup;
  lanes: { value: string; stages: StageCount[] }[];
}

/** One lane as a ticket filter; an empty `value` selects tickets without one. */
export interface TicketFilter {
  group: TicketGroup;
  value: string;
}

export interface Page<T> {
  data: T[];
  next_cursor: string | null;
}

export interface TicketPullRequestOutput {
  type: "pull_request";
  url: string;
}

export interface TicketEdit {
  priority?: 0 | 1 | 2 | 3 | 4;
  outputs?: TicketPullRequestOutput[];
  title?: string;
  description?: string;
  stage_id?: string;
  /** Labels to add, replacing same-key ones; the server guards sign-offs and caps the count. */
  add_labels?: TicketLabel[];
  remove_labels?: string[];
}

/** Query keys: a project's board, and each ticket with its activity, refresh as a whole. */
export const factoryKeys = {
  connectionRules: (projectId: string, provider: ConnectionRuleProvider) =>
    ["factory", projectId, "connection-rules", provider] as const,
  memory: (projectId: string) => ["factory", projectId, "memory"] as const,
  identities: (projectId: string) => ["factory", projectId, "identities"] as const,
  optIn: (projectId: string) => ["factory", projectId, "opt-in"] as const,
  settings: (projectId: string) => ["factory", projectId, "settings"] as const,
  spend: (projectId: string, days: number) => ["factory", projectId, "spend", days] as const,
  mandateProposals: (projectId: string) => ["factory", projectId, "mandate-proposals"] as const,
  mandateProposalState: (projectId: string, proposalId: string) =>
    ["factory", projectId, "mandate-proposal-state", proposalId] as const,
  board: (projectId: string) => ["factory", projectId, "board"] as const,
  ownerFilterCandidates: (projectId: string, viewer: string) =>
    [
      "factory",
      projectId,
      "owner-filter-candidates",
      getOmnigentServerIdentity(),
      getApiBasePath(),
      viewer,
    ] as const,
  boardView: (projectId: string, viewer: string | null, actions: TicketActions) =>
    [
      "factory",
      projectId,
      "board",
      "view",
      getOmnigentServerIdentity(),
      getApiBasePath(),
      viewer,
      actions.needs ?? null,
      actions.owner ?? null,
      ...(actions.kind === undefined ? [] : ["kind", actions.kind]),
      ...(actions.priority === undefined
        ? []
        : ["priority", [...new Set(actions.priority)].toSorted()]),
    ] as const,
  boardStageLanes: (projectId: string, viewer: string | null) => {
    const prefix = factoryKeys.boardView(projectId, viewer, {}).slice(0, -2);
    return ({ queryKey }: { queryKey: readonly unknown[] }) => {
      if (!prefix.every((part, index) => queryKey[index] === part)) return false;
      const [needs, owner, segment, priorities, lane] = queryKey.slice(prefix.length);
      return (
        owner === null &&
        ((needs === null && segment === "lane") ||
          ((needs === null || typeof needs === "string") &&
            segment === "priority" &&
            Array.isArray(priorities) &&
            lane === "lane"))
      );
    };
  },
  boardReadState: (projectId: string, viewer: string | null) =>
    [
      "factory",
      projectId,
      "board",
      "read-state",
      getOmnigentServerIdentity(),
      getApiBasePath(),
      viewer,
    ] as const,
  boardSeenAcknowledgements: (projectId: string, viewer: string | null) =>
    [
      "factory",
      projectId,
      "board",
      "seen-acknowledgements",
      getOmnigentServerIdentity(),
      getApiBasePath(),
      viewer,
    ] as const,
  slackLinks: (projectId: string) => ["factory", projectId, "slack-links"] as const,
  connections: (projectId: string) => ["factory", projectId, "connections"] as const,
  ticket: (projectId: string, ticketId: string) =>
    ["factory", projectId, "ticket", ticketId] as const,
  ticketOwnerReload: (projectId: string, ticketId: string) =>
    ["factory", projectId, "ticket-owner-reload", ticketId] as const,
  /** The ticket's linked pull requests, under its `ticket` key. */
  ticketPullRequests: (projectId: string, ticketId: string) =>
    ["factory", projectId, "ticket", ticketId, "pull-requests"] as const,
  /** Every page's pull request statuses, outside the `ticket` key so its writes don't read GitHub. */
  ticketPullRequestStatuses: (projectId: string, ticketId: string) =>
    ["factory", projectId, "pull-request-status", ticketId] as const,
  /** Every ticket's query, as a prefix of each `ticket` key. */
  tickets: (projectId: string) => ["factory", projectId, "ticket"] as const,
  files: (projectId: string) => ["factory", projectId, "files"] as const,
  fileList: (projectId: string) => ["factory", projectId, "files", "list"] as const,
  savedLinksAvailable: (projectId: string) =>
    ["factory", projectId, "files", "links-available"] as const,
  folders: (projectId: string) => ["factory", projectId, "files", "folders"] as const,
  file: (projectId: string, fileId: string) =>
    ["factory", projectId, "files", "detail", fileId] as const,
  ticketAttachments: (projectId: string, ticketId: string) =>
    ["factory", projectId, "ticket", ticketId, "attachments"] as const,
};

/** What a sandbox Slack manager's last Repair couldn't carry to its replacement. */
export interface SlackManagerRecovery {
  complete: boolean;
  since: string | null;
  older: boolean;
  unknown: string[];
  failed: string[];
}

/** A connection's Lead reply settings, as the server reads and saves them. */
export interface ReplySettings {
  allow_lead_reply: boolean;
  ask_ticket_link: boolean;
  /** Slack only. */
  post_as_bot: boolean;
}

/** Every Slack link and rule view carries its reply settings, for every reader. */
export interface ReplySettingsView extends ReplySettings {
  post_as_bot_available: boolean;
}

/** One Slack channel link; private watcher fields are present only for callers who may manage it. */
export interface SlackLink extends ReplySettingsView {
  manager_task_id?: string;
  retiring_manager_task_id?: string;
  created_manager_task_id?: string | null;
  desired_state?: "active" | "paused";
  manager_operation_pending?: boolean;
  manager_state?: "active" | "paused" | "starting" | "needs_repair" | "lead_not_started";
  manager_reason?: string;
  manager_recovery?: SlackManagerRecovery;
  id: string;
  channel_id: string;
  team_id: string | null;
  channel_name: string | null;
  linked_by?: string | null;
  linked_at: number;
}

export interface SlackLinkInput {
  channel_id: string;
  team_id?: string;
  channel_name?: string;
}

export interface ProjectConnections {
  object: "project.connections";
  configured_count: number;
  configured_count_more: boolean;
  source_scan_complete: boolean;
  sources: {
    provider: ConnectionRuleProvider;
    automation_count: number;
    states: string[];
  }[];
  slack_count: number;
  slack_count_more: boolean;
}

const WATCHER_STATE_LABELS: ReadonlyMap<string, string> = new Map([
  ["active", "Active"],
  ["completed", "Completed"],
  ["healthy", "Healthy"],
  ["paused", "Paused"],
  ["starting", "Starting"],
  ["needs_repair", "Needs repair"],
  ["lead_not_started", "Lead not started"],
]);

export function watcherStateLabel(state: string): string {
  return WATCHER_STATE_LABELS.get(state) ?? "Unavailable";
}

export type WatcherAction = "repair_watcher" | "reconnect_account" | "delivery_recovery";

export function watcherActionLabel(action: WatcherAction | null | undefined): string | undefined {
  switch (action) {
    case "repair_watcher":
      return "Connect a host, then repair the watcher. Repair keeps it paused or active.";
    case "reconnect_account":
      return "Reconnect the account that set up this connection.";
    case "delivery_recovery":
      return "Start the project's Lead so events can be delivered.";
    default:
      return undefined;
  }
}

export const CONNECTION_RULE_PROVIDERS = ["jira", "linear", "github", "pagerduty"] as const;
export type ConnectionRuleProvider = (typeof CONNECTION_RULE_PROVIDERS)[number];

interface ConnectionRuleRead extends ReplySettingsView {
  object: "project.connection_rule";
  id: string;
  project_id: string;
  provider: ConnectionRuleProvider;
  source_label: string;
  desired_state: string;
  health: { state: string; action?: WatcherAction | null };
  events: string[];
  can_manage: false;
}

interface ConnectionRuleManager extends Omit<ConnectionRuleRead, "can_manage" | "health"> {
  can_manage: true;
  health: { state: string; action: WatcherAction | null };
}

export type ConnectionRule = ConnectionRuleRead | ConnectionRuleManager;

/** A refused write, said plainly: the server stays the judge of who may do what. */
export function writeErrorMessage(error: unknown): string {
  const message = error instanceof Error ? error.message : "Something went wrong";
  if (error instanceof ApiError && error.status === 403) return `You can't do this: ${message}`;
  if (error instanceof ApiError && error.status === 409) return `Not saved: ${message}`;
  return message;
}

/** Recognize generic unmatched routes without hiding resource-specific refusals. */
export function factoryFilesUnsupported(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status === 404 &&
    ((error.code === null && error.message === "Not Found") ||
      (error.code === "not_found" && error.message === "Not found"))
  );
}

const PAGE = 50;
export const TICKET_EVENTS_PAGE_SIZE = PAGE;

function projectPath(projectId: string, rest = ""): string {
  return `/v1/projects/${encodeURIComponent(projectId)}${rest}`;
}

function ticketPath(projectId: string, ticketId: string, rest = ""): string {
  return projectPath(projectId, `/tickets/${encodeURIComponent(ticketId)}${rest}`);
}

/** A query string; an empty value stays (`owner=`), and a list repeats its key. */
function query(
  params: Record<string, string | number | readonly string[] | null | undefined>,
): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined) continue;
    for (const item of Array.isArray(value) ? value : [value]) search.append(key, String(item));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

// Deprecated previous-response fields; remove compatibility in 0.30.0.
function normalizeApproval<T extends { id: string }>(
  approval: T & { key?: string; required?: boolean; enabled?: boolean },
): T {
  const normalized = { ...approval, id: approval.id ?? approval.key ?? "" };
  delete normalized.key;
  delete normalized.required;
  delete normalized.enabled;
  return normalized;
}

function normalizeWorkRules(rules: FactoryWorkRules): FactoryWorkRules {
  return {
    ...rules,
    approvals: rules.approvals?.map((rule) => ({
      ...normalizeApproval(rule),
      ...(rules.format === 2 && { enabled: rule.enabled, required: rule.required }),
      when: rule.when.map((group) => ({ ...group, stages: group.stages ?? [] })),
    })),
  };
}

function normalizeFactoryResponse<T>(value: T): T {
  if (!value || typeof value !== "object") return value;
  if ("work_rules" in value || "software_template" in value) {
    const settings = value as T & FactorySettings;
    // Deprecated confirmation_key response alias; remove in 0.30.0.
    const limits = settings.approval_limits as FactorySettings["approval_limits"] & {
      confirmation_key?: string;
    };
    return {
      ...settings,
      ...(limits && {
        approval_limits: {
          ...limits,
          confirmation_id: limits.confirmation_id ?? limits.confirmation_key ?? "",
        },
      }),
      ...(settings.work_rules && { work_rules: normalizeWorkRules(settings.work_rules) }),
      ...(settings.software_template && {
        software_template: normalizeWorkRules(settings.software_template),
      }),
    };
  }
  return value;
}

/** Normalizes a sign-offs response; an older server may return pending rows without approvals. */
function normalizeTicketSignOffs(signOffs: TicketSignOffs): TicketSignOffs {
  return {
    ...signOffs,
    approvals: signOffs.approvals?.map((row) => ({
      ...normalizeApproval(row),
      ...(row.required === false && { required: false }),
      stages: row.stages ?? [],
    })),
    pending: signOffs.pending.map((row) => ({
      ...normalizeApproval(row),
      stages: (row as { stages?: string[] }).stages ?? [],
    })),
    stored_commits: (signOffs.stored_commits ?? []).map(normalizeApproval),
  };
}

async function request<T>(
  path: string,
  init?: AuthenticatedRequestInit,
  managerSetup = false,
  observer?: ReturnType<typeof observeFactoryRoleResource>,
): Promise<T> {
  try {
    const res =
      managerSetup && init
        ? await managerSetupFetch(path, init)
        : await authenticatedFetch(path, init);
    if (!res.ok) throw await apiErrorFromResponse(res);
    const value = normalizeFactoryResponse((await res.json()) as T);
    observer?.succeeded();
    return value;
  } catch (error) {
    observer?.failed(error);
    throw error;
  }
}

function send<T>(
  path: string,
  method: string,
  body: unknown,
  managerSetup = false,
  retry: Pick<AuthenticatedRequestInit, "retryRateLimited" | "replaces"> = {},
): Promise<T> {
  return request<T>(
    path,
    {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      ...retry,
    },
    managerSetup,
  );
}

export interface TicketOwnerChange {
  owner_id: string;
  expected_owner_id: string | null;
}

export function reassignTicketOwner(
  projectId: string,
  ticketId: string,
  change: TicketOwnerChange,
): Promise<Ticket> {
  return send(
    projectPath(projectId, `/tickets/${encodeURIComponent(ticketId)}/owner`),
    "POST",
    change,
  );
}

export function listTicketOwnerCandidates(
  projectId: string,
  after: string | null,
): Promise<Page<{ user_id: string }>> {
  return request(projectPath(projectId, `/tickets/owner-candidates${query({ after, limit: 50 })}`));
}

export function getFactorySettings(projectId: string): Promise<FactorySettings> {
  return request(
    projectPath(projectId, "/factory"),
    undefined,
    false,
    observeFactoryRoleResource(projectId, "settings"),
  );
}

export function getFactorySpend(projectId: string, days: number): Promise<FactorySpend> {
  return request(projectPath(projectId, `/factory/beta/spend${query({ days })}`));
}

export interface FactoryMemoryPage {
  entries: { path: string; snippet: string }[];
  next_page_token: string | null;
}

export interface FactoryMemoryEntry {
  path: string;
  text: string;
}

export function listFactoryMemoryEntries(
  projectId: string,
  pageToken: string | null,
  signal?: AbortSignal,
  pathPrefix = "/",
): Promise<FactoryMemoryPage> {
  return request(
    projectPath(
      projectId,
      `/memory/entries${query({ path_prefix: pathPrefix, page_size: 50, page_token: pageToken })}`,
    ),
    { signal },
  );
}

export function getFactoryMemoryEntry(
  projectId: string,
  path: string,
  signal?: AbortSignal,
): Promise<FactoryMemoryEntry> {
  return request(projectPath(projectId, `/memory/entry${query({ path })}`), { signal });
}

export function searchFactoryMemoryEntries(
  projectId: string,
  text: string,
  pageToken: string | null,
  signal?: AbortSignal,
): Promise<{ hits: FactoryMemoryPage["entries"]; next_page_token: string | null }> {
  return request(projectPath(projectId, "/memory/search"), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ query: text, path_prefix: "/", limit: 50, page_token: pageToken }),
    retryRateLimited: true,
    signal,
  });
}

export function saveFactoryMemoryEntry(projectId: string, path: string, text: string) {
  return send<FactoryMemoryEntry>(
    projectPath(projectId, "/memory/entry"),
    "PUT",
    { path, text },
    false,
    { retryRateLimited: false },
  );
}

export function deleteFactoryMemoryEntry(projectId: string, path: string) {
  return request<{ deleted: boolean }>(projectPath(projectId, `/memory/entry${query({ path })}`), {
    method: "DELETE",
    retryRateLimited: false,
  });
}

export async function updateWorkRules(
  projectId: string,
  rules:
    | FactoryWorkRules
    | { action: "add_kinds"; kinds: Omit<FactoryWorkRules["kinds"][number], "id">[] }
    | { action: "add" | "remove"; value: string; start?: { instructions?: string } },
  fingerprint: string | undefined,
): Promise<FactorySettings> {
  const res = await authenticatedFetch(projectPath(projectId, "/factory/settings"), {
    method: "PATCH",
    headers: {
      "Content-Type": "application/json",
      ...(fingerprint ? { "If-Match": `"${fingerprint}"` } : {}),
    },
    body: JSON.stringify({ work_rules: rules }),
    // Replaying the entire registry later could overwrite a newer edit.
    retryRateLimited: false,
  });
  return readFactoryFormResponse(res);
}

async function readFactoryFormResponse<T>(res: Response): Promise<T> {
  if (!res.ok) {
    // Form validation uses FastAPI's structured detail.
    if (res.status === 422) {
      const body = (await res
        .clone()
        .json()
        .catch(() => null)) as {
        detail?: { msg?: unknown }[];
      } | null;
      if (Array.isArray(body?.detail)) {
        const message = body.detail
          .map((issue) => issue?.msg)
          .filter((item) => typeof item === "string")
          .join(" ");
        if (message) throw new ApiError(message, res.status, null);
      }
    }
    throw await apiErrorFromResponse(res);
  }
  return normalizeFactoryResponse((await res.json()) as T);
}

/** The owner's opt-in state; an off or unavailable Factory project reads as absent. */
export async function getFactoryOptInSettings(projectId: string): Promise<FactorySettings | null> {
  try {
    return await getFactorySettings(projectId);
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null;
    throw error;
  }
}

/** Sanitized provider and Slack counts for any project reader. */
export async function getProjectConnections(projectId: string): Promise<ProjectConnections | null> {
  try {
    return await request(projectPath(projectId, "/factory/connections"));
  } catch (error) {
    if (factoryFilesUnsupported(error)) return null;
    throw error;
  }
}

/** One page of Slack channels; watcher internals are returned only to callers who may manage them. */
export function listSlackLinks(
  projectId: string,
  after: string | null = null,
): Promise<Page<SlackLink>> {
  return request(projectPath(projectId, `/slack/links${query({ after, limit: PAGE })}`));
}

function validateConnectionRule(rule: ConnectionRule): ConnectionRule {
  if (
    !rule ||
    rule.object !== "project.connection_rule" ||
    typeof rule.id !== "string" ||
    typeof rule.project_id !== "string" ||
    !CONNECTION_RULE_PROVIDERS.includes(rule.provider) ||
    typeof rule.source_label !== "string" ||
    typeof rule.desired_state !== "string" ||
    typeof rule.health?.state !== "string" ||
    (rule.health.action != null && typeof rule.health.action !== "string") ||
    (rule.can_manage && rule.health.action === undefined) ||
    !Array.isArray(rule.events) ||
    !rule.events.every((event) => typeof event === "string") ||
    typeof rule.can_manage !== "boolean"
  )
    throw new Error("Invalid connection rule response");
  return rule;
}

/** One manually requested page, in rule-id order, with at most 50 rows. */
export async function listConnectionRules(
  projectId: string,
  provider: ConnectionRuleProvider,
  after: string | null,
  signal?: AbortSignal,
): Promise<Page<ConnectionRule>> {
  const page = await request<Page<ConnectionRule>>(
    projectPath(projectId, `/connections/rules${query({ provider, after, limit: PAGE })}`),
    { signal, retryRouting: false },
  );
  if (
    !page ||
    !Array.isArray(page.data) ||
    page.data.length > PAGE ||
    (page.next_cursor !== null && typeof page.next_cursor !== "string")
  )
    throw new Error("Invalid connection rules page");
  for (const row of page.data) {
    const rule = validateConnectionRule(row);
    if (rule.project_id !== projectId || rule.provider !== provider)
      throw new Error("Unexpected connection rule");
  }
  return page;
}

/** Replace a rule's reply settings (owner only); rules have no Post as @omni. */
export async function saveConnectionRuleReplySettings(
  projectId: string,
  ruleId: string,
  { allow_lead_reply, ask_ticket_link }: ReplySettings,
): Promise<ConnectionRule> {
  return validateConnectionRule(
    await send(
      projectPath(projectId, `/connections/rules/${encodeURIComponent(ruleId)}/reply-settings`),
      "PUT",
      { allow_lead_reply, ask_ticket_link },
    ),
  );
}

/** Replace a Slack link's reply settings for an authorized caller. */
export function saveSlackReplySettings(
  projectId: string,
  linkId: string,
  { allow_lead_reply, ask_ticket_link, post_as_bot }: ReplySettings,
): Promise<SlackLink> {
  return send(
    projectPath(projectId, `/slack/links/${encodeURIComponent(linkId)}/reply-settings`),
    "PUT",
    { allow_lead_reply, ask_ticket_link, post_as_bot },
  );
}

/** Link a Slack channel to a Factory project for an authorized caller. */
export function linkSlackChannel(projectId: string, link: SlackLinkInput): Promise<SlackLink> {
  return send(projectPath(projectId, "/slack/links"), "POST", link, true);
}

/** Repair the owner's automation for a linked Slack channel. */
export function repairSlackManager(projectId: string, linkId: string): Promise<SlackLink> {
  return send(
    projectPath(projectId, `/slack/links/${encodeURIComponent(linkId)}/repair`),
    "POST",
    {},
    true,
  );
}

/** Change the desired watcher state through its owning channel link. */
export function setSlackWatcherPaused(
  projectId: string,
  linkId: string,
  paused: boolean,
): Promise<SlackLink> {
  return send(
    projectPath(
      projectId,
      `/slack/links/${encodeURIComponent(linkId)}/${paused ? "pause" : "resume"}`,
    ),
    "POST",
    {},
  );
}

/** Unlink a Slack channel from a Factory project for an authorized caller. */
export function unlinkSlackChannel(
  projectId: string,
  linkId: string,
): Promise<{ id: string; deleted: boolean }> {
  return request(projectPath(projectId, `/slack/links/${encodeURIComponent(linkId)}`), {
    method: "DELETE",
  });
}

export function getTicketSummary(
  projectId: string,
): Promise<{ stages: (StageCount & { count: number })[] }>;
export function getTicketSummary(
  projectId: string,
  actions: TicketActions,
  q?: string,
  signal?: AbortSignal,
): Promise<{ stages: StageCount[] }>;
export function getTicketSummary(
  projectId: string,
  actions: TicketActions = {},
  q?: string,
  signal?: AbortSignal,
): Promise<{ stages: StageCount[] }> {
  return request<{ stages: StageCount[] }>(
    projectPath(projectId, `/tickets/summary${query({ ...actionParams(actions), q })}`),
    { signal },
  ).then((page) => ownerFiltered(page, actions));
}

/** Replace the project's stages, moving removed stages' tickets (Editor). */
export function editStages(projectId: string, edit: StageEdit): Promise<FactorySettings["stages"]> {
  return send(projectPath(projectId, "/factory/stages"), "PUT", edit);
}

/** Renew live-state freshness only after a successful page read. */
async function ticketPage(
  path: string,
  signal?: AbortSignal,
  actions: TicketActions = {},
): Promise<Page<Ticket>> {
  const page = ownerFiltered(await request<Page<Ticket>>(path, { signal }), actions);
  const receivedAt = Date.now();
  return {
    ...page,
    data: page.data.map((ticket) =>
      ticket.card_status
        ? { ...ticket, card_status: { ...ticket.card_status, receivedAt } }
        : ticket,
    ),
  };
}

function kindFiltered<T>(page: T, kind: string | undefined): T {
  if (kind !== undefined) {
    const applied = page as { group?: unknown; value?: unknown };
    if (applied.group !== "kind" || applied.value !== kind)
      throw new ApiError("This server can't filter tickets by Kind.", 409, null);
  }
  return page;
}

/** One page of a stage's tickets, newest first. */
export function listTickets(
  projectId: string,
  stageId: string,
  after: string | null,
  actions: TicketActions = {},
  signal?: AbortSignal,
): Promise<Page<Ticket>> {
  return ticketPage(
    projectPath(
      projectId,
      `/tickets${query({ stage_id: stageId, after, limit: PAGE, ...actionParams(actions), kind: actions.kind })}`,
    ),
    signal,
    actions,
  ).then((page) => kindFiltered(page, actions.kind));
}

/** One page of the project's tickets, newest first, in one stage or, without `stageId`, all of them. */
export function listProjectTickets(
  projectId: string,
  options: { stageId?: string; after?: string | null; limit: number },
  signal?: AbortSignal,
): Promise<Page<Ticket>> {
  return ticketPage(
    projectPath(
      projectId,
      `/tickets${query({ stage_id: options.stageId, after: options.after, limit: options.limit })}`,
    ),
    signal,
  );
}

/** One page of tickets in a stage's lane. */
const CELL_PAGE = 10;

/**
 * One page of a board cell, a stage's tickets in one lane, newest first. Its cursor
 * continues only this cell, and a page can be short while more remain.
 */
export async function listCellTickets(
  projectId: string,
  stageId: string,
  filter: TicketFilter,
  after: string | null,
  signal?: AbortSignal,
  actions: TicketActions = {},
): Promise<Page<Ticket>> {
  const owners = typeof actions.owner === "string" ? [actions.owner] : actions.owner;
  if (filter.group === "owner" && owners?.length && !owners.includes(filter.value)) {
    return { data: [], next_cursor: null };
  }
  const params = {
    ...actionParams(actions),
    stage_id: stageId,
    [filter.group]: filter.value,
    after,
    limit: CELL_PAGE,
  };
  const page = await ticketPage(projectPath(projectId, `/tickets${query(params)}`), signal, {
    ...actions,
    owner: params.owner,
  });
  return kindFiltered(page, filter.group === "kind" ? filter.value : undefined);
}

/** One page of the lanes the board splits into when grouped by *group*. */
export function listTicketLanes(
  projectId: string,
  group: TicketGroup,
  after: string | null,
  signal?: AbortSignal,
): Promise<TicketGroupLanePage> {
  return request(projectPath(projectId, `/tickets/lanes${query({ group, after })}`), { signal });
}

/** Most lanes one counts request takes. */
export const TICKET_COUNTS_MAX_LANES = 8;

/** Counts grouped cells, or stage totals with `group=null` and a Priority selection. */
export function getTicketCounts(
  projectId: string,
  group: null,
  values: readonly string[],
  signal?: AbortSignal,
  actions?: TicketActions,
): Promise<{ stages: StageCount[] }>;
export function getTicketCounts(
  projectId: string,
  group: TicketGroup,
  values: readonly string[],
  signal?: AbortSignal,
  actions?: TicketActions,
): Promise<TicketGroupCounts>;
export function getTicketCounts(
  projectId: string,
  group: TicketGroup | null,
  values: readonly string[],
  signal?: AbortSignal,
  actions: TicketActions = {},
): Promise<TicketGroupCounts | { stages: StageCount[] }> {
  const path = projectPath(
    projectId,
    `/tickets/counts${query({ group, value: group === null ? undefined : values, ...actionParams(actions) })}`,
  );
  return request<TicketGroupCounts | { stages: StageCount[] }>(path, { signal }).then((page) =>
    ownerFiltered(page, actions),
  );
}

/** A capped count as shown: "100+" past the cap. */
export function formatTicketCount(count: TicketCount): string {
  return count.count === null ? "Count unavailable" : `${count.count}${count.more ? "+" : ""}`;
}

/** Which of the same page of a stage's tickets have activity the caller hasn't read. */
export function getReadState(
  projectId: string,
  stageId: string,
  after: string | null,
  actions: TicketActions = {},
): Promise<Page<TicketReadState>> {
  return request<Page<TicketReadState>>(
    projectPath(
      projectId,
      `/read-state${query({ stage_id: stageId, after, limit: PAGE, ...actionParams(actions) })}`,
    ),
  ).then((page) => ownerFiltered(page, actions));
}

/** Tickets whose title or description holds every word of *q*, newest first. */
export function searchTickets(
  projectId: string,
  q: string,
  after: string | null,
  signal?: AbortSignal,
  actions: TicketActions = {},
): Promise<Page<TicketSearchResult>> {
  return request<Page<TicketSearchResult>>(
    projectPath(projectId, `/tickets/search${query({ q, after, ...actionParams(actions) })}`),
    { signal },
  ).then((page) => ownerFiltered(page, actions));
}

export function getTicket(projectId: string, ticketId: string): Promise<Ticket> {
  return request(ticketPath(projectId, ticketId));
}

export function getTicketByNumber(
  projectId: string,
  ticketRef: string,
  signal?: AbortSignal,
): Promise<{ id: string; project_id: string; number: number }> {
  return request(projectPath(projectId, `/tickets/numbers/${encodeURIComponent(ticketRef)}`), {
    signal,
  });
}

/** One page of activity in the requested direction; after continues that direction. */
export function listTicketEvents(
  projectId: string,
  ticketId: string,
  after: string | null,
  newestFirst = false,
  sincePosition?: number,
  beforePosition?: number,
): Promise<Page<TicketEvent>> {
  return request(
    ticketPath(
      projectId,
      ticketId,
      `/events${query({ after, limit: TICKET_EVENTS_PAGE_SIZE, newest_first: newestFirst ? "true" : undefined, since_position: sincePosition, before_position: beforePosition })}`,
    ),
  );
}

export function listTicketSessions(
  projectId: string,
  ticketId: string,
  after: string | null = null,
): Promise<Page<TicketSession>> {
  return request(ticketPath(projectId, ticketId, `/sessions${query({ after, limit: PAGE })}`));
}

export interface TicketSignOffs {
  membership?: string | null;
  approvals?: {
    id: string;
    name: string;
    /** Deprecated legacy Optional display; remove in 0.30.0. */
    required?: boolean;
    stages: string[];
    ask_at?: "start" | "completion";
    applies: boolean;
    recorded: boolean;
    approvers?: Approvers;
    approved_by?: string | null;
    scope: "ticket" | "commit";
    action: "approve" | "withdraw" | null;
    unavailable_reason: string | null;
  }[];
  snapshot: string;
  last_position: number;
  pending: {
    id: string;
    scope: "ticket" | "commit";
    eligible: boolean;
    action: "approve" | null;
    unavailable_reason: string | null;
  }[];
  stored_commits: { id: string; sha: string; freshness: "unverified" }[];
}

export interface TicketSignOffSubmission {
  sha?: string;
  id: string;
  withdraw?: boolean;
  snapshot: string;
}

/** Requirements and caller eligibility, independent of whether an ask is open. */
export function getTicketSignOffs(
  projectId: string,
  ticketId: string,
  signal?: AbortSignal,
): Promise<TicketSignOffs> {
  return request<TicketSignOffs>(ticketPath(projectId, ticketId, "/sign-offs"), { signal }).then(
    normalizeTicketSignOffs,
  );
}

/** An explicit human decision against a requirement snapshot; never retried automatically. */
export function approveTicketSignOff(
  projectId: string,
  ticketId: string,
  submission: TicketSignOffSubmission,
): Promise<TicketSignOffs> {
  // Deprecated key-only requests support older servers; remove in 0.30.0.
  const { id, ...decision } = submission;
  return send<TicketSignOffs>(
    ticketPath(projectId, ticketId, "/sign-offs"),
    "POST",
    { ...decision, key: id },
    false,
    { retryRateLimited: false },
  ).then(normalizeTicketSignOffs);
}

/** One page of the ticket's linked pull requests, newest first; a link can recur later. */
export function listTicketPullRequests(
  projectId: string,
  ticketId: string,
  after: string | null = null,
): Promise<Page<{ url: string }>> {
  return request(ticketPath(projectId, ticketId, `/pull-requests${query({ after })}`));
}

/** The linked pull requests on the page at *after* that GitHub shows; others are left out. */
export function getTicketPullRequestStatuses(
  projectId: string,
  ticketId: string,
  after: string | null = null,
): Promise<{ data: TicketPullRequestRead[] }> {
  return request(ticketPath(projectId, ticketId, `/pull-requests/status${query({ after })}`));
}

/** File a ticket in the project's first stage. */
export function createTicket(
  projectId: string,
  ticket: { title: string; description: string; labels?: TicketLabel[] },
): Promise<Ticket> {
  // A new ticket only adds, so one the rate limiter refused waits out the limit and is sent again.
  return send(projectPath(projectId, "/tickets"), "POST", ticket, false, {
    retryRateLimited: true,
  });
}

/** Edit or move a ticket (Editor). */
export function updateTicket(
  projectId: string,
  ticketId: string,
  edit: TicketEdit,
): Promise<Ticket> {
  // A stage move waits out a rate limit and is sent again. A newer move of the ticket,
  // from the board or the ticket panel, supersedes one still waiting, whose late retry
  // would move it back. Other edits are sent once.
  const stageMove = edit.stage_id !== undefined && Object.keys(edit).length === 1;
  return send(
    ticketPath(projectId, ticketId),
    "PATCH",
    edit,
    false,
    stageMove ? { retryRateLimited: true, replaces: `factory-ticket:${ticketId}:stage` } : {},
  );
}

export function commentOnTicket(
  projectId: string,
  ticketId: string,
  text: string,
): Promise<{ ticket: Ticket; comment: TicketEvent }> {
  // A comment only adds, so one the rate limiter refused waits out the limit and is sent again.
  return send(ticketPath(projectId, ticketId, "/comments"), "POST", { text }, false, {
    retryRateLimited: true,
  });
}

/** Record that the caller has read *ticketId* up to *position*. */
export function markTicketSeen(
  projectId: string,
  ticketId: string,
  position: number,
): Promise<{ ticket_id: string; seen_position: number }> {
  return send(ticketPath(projectId, ticketId, "/seen"), "POST", { position });
}

/** One page of projects shared with the caller while Factory is enabled. */
export function listSharedFactoryProjects(
  after: string | null,
  signal?: AbortSignal,
): Promise<Page<{ id: string; name: string; owner_id?: string | null }>> {
  return request(`/v1/factory/shared-projects${query({ after, limit: 200 })}`, { signal });
}

/** A bounded shared-project window, including pages with no visible projects. */
export async function listBoardReaderSharedProjects(signal?: AbortSignal) {
  const projects: Awaited<ReturnType<typeof listSharedFactoryProjects>>["data"] = [];
  const cursors = new Set<string>();
  let after: string | null = null;
  for (let pageIndex = 0; pageIndex < 5; pageIndex++) {
    // Each request needs the preceding page's cursor.
    // eslint-disable-next-line no-await-in-loop
    const page = await listSharedFactoryProjects(after, signal);
    projects.push(...page.data);
    if (page.next_cursor === null) return { projects, truncated: false };
    if (cursors.has(page.next_cursor)) throw new Error("Shared project paging did not advance");
    cursors.add(page.next_cursor);
    after = page.next_cursor;
  }
  return { projects, truncated: true };
}

/** The levels a Factory project is shared at, lowest first, as its share routes name them. */
export const FACTORY_SHARE_LEVELS = ["viewer", "editor", "manager"] as const;
export type FactoryShareLevel = (typeof FACTORY_SHARE_LEVELS)[number];

/** A person the project is shared with; its owner always manages it and is never listed. */
export interface FactoryShare {
  user_id: string;
  level: FactoryShareLevel;
  /** Listed shares only: who granted the current level. */
  granted_by?: string | null;
  /** Whether their own Factory flag is on; off, they still use the project at their level. */
  factory_enabled: boolean;
}

export interface FactorySharesPage extends Page<FactoryShare> {
  /** Live deployment policy; older servers omit this and offer all three levels. */
  grantable_levels?: FactoryShareLevel[];
}

/** Only a Manager, the owner included, may list, grant or revoke a project's shares. */
export function canManageShares(level: number): boolean {
  // Ranked, so a Comment grant (raw value 5) does not count as Manager.
  return grantCovers(level, LEVEL_MANAGE);
}

/** A project's shares, apart from `factoryKeys` so a share change refreshes only them. */
export function factorySharesKey(projectId: string) {
  return ["factory", projectId, "shares"] as const;
}

/** The share route's page cap. */
const SHARE_PAGE = 100;

function sharePath(projectId: string, userId?: string): string {
  const base = projectPath(projectId, "/factory/shares");
  return userId === undefined ? base : `${base}/${encodeURIComponent(userId)}`;
}

/** One page of the project's shares, by user id (Manager, in person). */
export function listFactoryShares(
  projectId: string,
  after: string | null,
): Promise<FactorySharesPage> {
  return request(`${sharePath(projectId)}${query({ after, limit: SHARE_PAGE })}`);
}

/** Share the project with a person at *level*, replacing their earlier level (Manager). */
export function shareFactoryProject(
  projectId: string,
  userId: string,
  level: FactoryShareLevel,
): Promise<FactoryShare> {
  return send(sharePath(projectId, userId), "PUT", { level });
}

/** Take a person's share away; it answers 204 with no body (Manager). */
export async function revokeFactoryShare(projectId: string, userId: string): Promise<void> {
  const res = await authenticatedFetch(sharePath(projectId, userId), { method: "DELETE" });
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/** A project identity: a named role whose sessions do the project's work. */
export interface ProjectIdentity {
  /** `orchestrator` for the Lead. */
  id: string;
  name: string;
  is_lead: boolean;
  /** What this identity does in this project. */
  instructions: string;
  agent_id?: string | null;
  /** A sparse overlay on the project's session defaults. */
  session_overrides: Record<string, unknown>;
  /** The session bound to the identity; it may have ended since. */
  active_session_id: string | null;
  /** Optional sidebar summary; older servers omit it. */
  active_session?: {
    id: string;
    title: string | null;
    state: string;
    pending_elicitations_count: number;
    blocked_on: string | null;
    updated_at: number;
    host_id?: string | null;
    harness?: string | null;
    sandbox_status?: "starting" | "failed" | null;
    is_sandbox?: boolean;
  } | null;
  session_started_by?: string;
  session_stopped_by?: string;
  /** Set when an agent created the identity. */
  created_by_session_id: string | null;
  /** Whether it receives the project's routed events. */
  router: boolean;
  /** Whether it's the Reviewer the owner chose. */
  reviewer?: boolean;
  /**
   * The owner-only settings that are set, the agent reference included. Only the owner
   * and the owner's agents see their values; everyone else gets these names only.
   */
  owner_set?: string[];
  /**
   * Whether the role's agent is the one the role was given — the copy of the
   * project's default made at creation, whose id the role itself derives —
   * rather than one its owner chose. Absent on older servers, where a set
   * agent is always a choice.
   */
  agent_is_role_copy?: boolean;
  /** The role's own saved permission mode; null when it inherits one. */
  saved_permission_mode?: string | null;
  /** Resolved for the next launch. Older servers omit these fields. */
  effective_harness?: string | null;
  effective_permission_mode?: string | null;
  available_permission_modes?: string[];
  retired: { retired_at: number; reason: string } | null;
}

export interface IdentityPage extends Page<ProjectIdentity> {
  router_identity_id: string | null;
  /** Manager Lead starts and Lead Stop are available only when explicitly supported. */
  lead_session_controls?: boolean;
  reviewer_identity_id?: string | null;
  /** Ordered reviewers; older servers expose only `reviewer_identity_id`. */
  reviewer_identity_ids?: string[];
}

/** A change to an identity; `session_overrides` replaces the whole overlay. */
export interface IdentityEdit {
  agent_id?: string | null;
  name?: string;
  instructions?: string;
  session_overrides?: Record<string, unknown>;
}

/** What the start route answers: the identity's session, and whether it just started. */
export interface IdentitySessionStart {
  identity_id: string;
  session_id: string;
  created: boolean;
  previous_session_id?: string;
  session_notice?: string;
}

/** The Lead's id in the API. */
export const LEAD_IDENTITY_ID = "orchestrator";
/** Most identities a project lists at once; the server caps a project well below it. */
const IDENTITY_PAGE = 100;

/** Change the project's mandate (Manager or owner, in person). */
export function updateMandate(projectId: string, mandate: string): Promise<FactorySettings> {
  return send(projectPath(projectId, "/factory/settings"), "PATCH", { mandate });
}

/** Replace the projects whose Leads may read this board (owner only). */
export async function setBoardReaders(
  projectId: string,
  readers: string[],
): Promise<FactorySettings | null> {
  const response = await authenticatedFetch(projectPath(projectId, "/factory/settings"), {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ board_readers: readers }),
    // Replaying the whole list later could overwrite a newer edit from another device.
    retryRateLimited: false,
  });
  if (!response.ok) throw await apiErrorFromResponse(response);
  // A successful write without a settings snapshot needs a fresh read.
  const body = await response.text();
  const settings = body ? (JSON.parse(body) as FactorySettings | null) : null;
  return settings?.stages && Array.isArray(settings.board_readers) ? settings : null;
}

/** Set the helper limit each role is asked to keep to (Manager or owner, in person). */
export function updateMaxConcurrentHelpers(
  projectId: string,
  limit: number,
): Promise<FactorySettings> {
  return send(projectPath(projectId, "/factory/settings"), "PATCH", {
    max_concurrent_helpers: limit,
  });
}

/** An agent's suggested replacement for the whole mandate, waiting for a person (beta). */
export interface MandateProposal {
  id: string;
  text: string;
  source_session_id: string | null;
  updated_at: number;
  /** From an older server, which keeps one listed: its session has proposed again since. */
  replaced?: boolean;
}

/** A page of a project's waiting mandate proposals. */
export interface MandateProposalsPage {
  items: MandateProposal[];
  next_cursor: string | null;
  /** Those an older server listed though their session replaced them, left out of `items`. */
  replaced?: MandateProposal[];
}

/**
 * A project's waiting mandate proposals; the server keeps at most 50 per project. The server
 * resolves one its session replaced, and those an older server still lists are set apart.
 */
export async function listMandateProposals(projectId: string): Promise<MandateProposalsPage> {
  const page = await request<MandateProposalsPage>(
    projectPath(projectId, "/factory/mandate-proposals"),
  );
  const { waiting, replaced } = partitionProposals(page.items);
  return { items: waiting, next_cursor: page.next_cursor, replaced };
}

function mandateProposalPath(projectId: string, proposalId: string, action: string): string {
  return projectPath(
    projectId,
    `/factory/mandate-proposals/${encodeURIComponent(proposalId)}/${action}`,
  );
}

/** Make a proposal the mandate (Manager or owner, in person). */
export function acceptMandateProposal(
  projectId: string,
  proposalId: string,
): Promise<{ accepted: boolean }> {
  return request(mandateProposalPath(projectId, proposalId, "accept"), { method: "POST" });
}

/**
 * Save *text*, the person's edit of a proposal, as the mandate in its place (Manager or
 * owner, in person). A server without edited accepts answers its unmatched route and
 * changes nothing; `edited` says whether the text differed from the proposal.
 */
export function acceptEditedMandateProposal(
  projectId: string,
  proposalId: string,
  text: string,
): Promise<{ accepted: boolean; edited: boolean }> {
  return send(mandateProposalPath(projectId, proposalId, "accept-edited"), "POST", { text });
}

/** Where a proposal stands: waiting, how a person resolved it, or resolved as replaced. */
export type MandateProposalState = "pending" | "accepted" | "edited" | "dismissed" | "replaced";

/** A proposal's text and state, kept 30 days after it's resolved. */
export interface MandateProposalStatus {
  id: string;
  state: MandateProposalState;
  text: string;
  /**
   * For a pending one still stored: a newer proposal from its session replaced it, so it can't
   * be accepted. An older server can't say.
   */
  replaced?: boolean;
}

/** One proposal by id, for its card; a 404 once it's unknown here or past those 30 days. */
export function getMandateProposalState(
  projectId: string,
  proposalId: string,
): Promise<MandateProposalStatus> {
  return request(
    projectPath(projectId, `/factory/mandate-proposals/${encodeURIComponent(proposalId)}`),
  );
}

/** Drop a proposal, leaving the mandate as it is (Manager or owner, in person). */
export function dismissMandateProposal(
  projectId: string,
  proposalId: string,
): Promise<{ dismissed: boolean }> {
  return request(mandateProposalPath(projectId, proposalId, "dismiss"), { method: "POST" });
}

/** Turn Factory on or off for the project: the owner only, in person. */
export function setFactoryEnabled(projectId: string, enabled: boolean): Promise<FactorySettings> {
  return send(projectPath(projectId, "/factory"), "PUT", { enabled });
}

function identityPath(projectId: string, identityId: string, rest = ""): string {
  return projectPath(projectId, `/identities/${encodeURIComponent(identityId)}${rest}`);
}

/** One bounded page of project identities, oldest first, with optional cancellation. */
export async function listIdentities(
  projectId: string,
  {
    after = null,
    signal,
    includeSessions = false,
  }: { after?: string | null; signal?: AbortSignal; includeSessions?: boolean } = {},
): Promise<IdentityPage> {
  const observer = observeFactoryRoleResource(projectId, "identities", signal);
  try {
    const page = await request<IdentityPage>(
      projectPath(
        projectId,
        `/identities${query({ after, limit: IDENTITY_PAGE, include_sessions: includeSessions ? "true" : undefined })}`,
      ),
      { signal },
    );
    const value = { ...page, data: page.data.map(normalizeIdentity) };
    observer.succeeded();
    return value;
  } catch (error) {
    observer.failed(error);
    throw error;
  }
}

function normalizeIdentity(identity: ProjectIdentity): ProjectIdentity {
  if (identity.agent_id !== null && typeof identity.agent_id !== "string") return identity;
  // New servers resolve the legacy alias; older servers still require it in the overlay.
  return {
    ...identity,
    session_overrides: Object.fromEntries(
      Object.entries(identity.session_overrides).filter(([key]) => key !== "agent_id"),
    ),
  };
}

/** Add an identity (Manager or owner). */
export async function createIdentity(
  projectId: string,
  identity: {
    name: string;
    instructions: string;
    agent_id?: string | null;
    session_overrides?: Record<string, unknown>;
  },
): Promise<ProjectIdentity> {
  return normalizeIdentity(
    await send<ProjectIdentity>(projectPath(projectId, "/identities"), "POST", identity),
  );
}

/** Managers edit roles; only the owner changes agent and credential-bearing settings. */
export async function updateIdentity(
  projectId: string,
  identityId: string,
  edit: IdentityEdit,
): Promise<ProjectIdentity> {
  return normalizeIdentity(
    await send<ProjectIdentity>(identityPath(projectId, identityId), "PATCH", edit),
  );
}

/** Retire a non-Lead role (Manager in person). */
export async function retireIdentity(
  projectId: string,
  identityId: string,
  reason: string,
): Promise<ProjectIdentity> {
  return normalizeIdentity(
    await send<ProjectIdentity>(identityPath(projectId, identityId, "/retire"), "POST", { reason }),
  );
}

/** Restore a retired role (Manager in person). */
export async function restoreIdentity(
  projectId: string,
  identityId: string,
): Promise<ProjectIdentity> {
  return normalizeIdentity(
    await request<ProjectIdentity>(identityPath(projectId, identityId, "/restore"), {
      method: "POST",
    }),
  );
}

/** Delete a non-Lead role (Manager in person); its sessions stay in the project. */
export function deleteIdentity(
  projectId: string,
  identityId: string,
): Promise<{ id: string; deleted: boolean }> {
  return request(identityPath(projectId, identityId), { method: "DELETE" });
}

/**
 * Open the identity's live session, or start one when it has none (the owner).
 * The route takes no body: the identity is in the path, and the server applies
 * only the identity's own settings.
 */
export async function startIdentitySession(
  projectId: string,
  identityId: string,
): Promise<IdentitySessionStart> {
  // Before a routing refusal, Start only makes idempotent repairs to stale sessions and
  // role agents. A resend repeats them harmlessly, just like a second click.
  const started = await request<IdentitySessionStart>(
    identityPath(projectId, identityId, "/session"),
    { method: "POST" },
    true,
  );
  const previousSessionId = started.previous_session_id;
  if (started.session_notice) {
    toast.info(started.session_notice, {
      ...(previousSessionId && {
        action: {
          label: "Open previous session",
          onClick: () => window.location.assign(previousSessionHref(previousSessionId)),
        },
      }),
    });
  }
  return started;
}

/** The previous session's page, under the deployment's base path. */
export function previousSessionHref(sessionId: string): string {
  return withBasePath(`/c/${encodeURIComponent(sessionId)}`);
}

export function stopIdentitySession(
  projectId: string,
  identityId: string,
): Promise<{ session_id: string | null; stopped: boolean }> {
  // Stop routing refusals precede writes, so the bounded setup replay is safe here too.
  return request(identityPath(projectId, identityId, "/session/stop"), { method: "POST" }, true);
}

/** Route project events to a role; null restores the server's default. */
export function setFactoryRouter(
  projectId: string,
  identityId: string | null,
): Promise<{ identity_id: string | null }> {
  return send(projectPath(projectId, "/factory/router"), "PUT", { identity_id: identityId });
}

/** A project owner or Manager chooses which role may review changes. */
export function setFactoryReviewer(
  projectId: string,
  identityId: string | null,
): Promise<{ identity_id: string | null }> {
  return send(projectPath(projectId, "/factory/reviewer"), "PUT", { identity_id: identityId });
}

/** The server permits at most five reviewers, with review-stage work sent to the first. */
export const FACTORY_REVIEWERS_MAX = 5;

/** An owner or Manager, in person, may choose reviewers; an empty list means owner only. */
export function setFactoryReviewers(
  projectId: string,
  identityIds: readonly string[],
): Promise<{ identity_id: string | null; identity_ids: string[] }> {
  return send(projectPath(projectId, "/factory/reviewer"), "PUT", { identity_ids: identityIds });
}

/** Most labels a ticket holds; the server refuses more. */
export const TICKET_LABELS_MAX = 20;

/** One page of the existing tickets *ticketId* lists as related, by id. */
export function listRelatedTickets(
  projectId: string,
  ticketId: string,
  after: string | null = null,
): Promise<Page<Ticket>> {
  return request(ticketPath(projectId, ticketId, `/related${query({ after, limit: PAGE })}`));
}

/** Choose the stage whose tickets go to the Reviewer (the owner, in person). */
export function setReviewStage(projectId: string, stageId: string): Promise<FactorySettings> {
  return send(projectPath(projectId, "/factory/settings"), "PATCH", { review_stage: stageId });
}

/** Hide the project's Home space suggestion for good (the owner, in person). */
export function dismissHomeSpaceSuggestion(projectId: string): Promise<FactorySettings> {
  return send(projectPath(projectId, "/factory/settings"), "PATCH", {
    home_space_suggestion_dismissed: true,
  });
}

/** Link or unlink the Space shown in the project's Home tab (the owner, in person). */
export async function setHomeSpace(
  projectId: string,
  spaceId: string | null,
  expectedHomeSpaceId?: string,
): Promise<FactorySettings> {
  const path = projectPath(projectId, "/factory/settings");
  const res = await authenticatedFetch(path, {
    method: "PATCH",
    retryRateLimited: true,
    replaces: `factory-project:${projectId}:home_space`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      home_space_id: spaceId,
      ...(expectedHomeSpaceId === undefined ? {} : { expected_home_space_id: expectedHomeSpaceId }),
    }),
  });
  if (
    spaceId === null &&
    expectedHomeSpaceId !== undefined &&
    (await refusesExpectedHomeSpace(res))
  ) {
    return setHomeSpace(projectId, null);
  }
  if (!res.ok) throw await apiErrorFromResponse(res);
  return normalizeFactoryResponse((await res.json()) as FactorySettings);
}

/**
 * Link *spaceId* as Home only while none is linked (the owner, in person). A server that can't
 * check that refuses the request, and it isn't retried, so an existing Home is never replaced.
 */
export function linkHomeSpaceIfEmpty(projectId: string, spaceId: string): Promise<FactorySettings> {
  return send(
    projectPath(projectId, "/factory/settings"),
    "PATCH",
    { home_space_id: spaceId, require_no_home_space: true },
    false,
    { retryRateLimited: true, replaces: `factory-project:${projectId}:home_space` },
  );
}

/** Older servers reject the conditional unlink field before applying any changes. */
async function refusesExpectedHomeSpace(res: Response): Promise<boolean> {
  if (res.status !== 422) return false;
  const body = (await res
    .clone()
    .json()
    .catch(() => null)) as { detail?: unknown } | null;
  return (
    Array.isArray(body?.detail) &&
    body.detail.some(
      (issue: { type?: unknown; loc?: unknown }) =>
        issue?.type === "extra_forbidden" &&
        Array.isArray(issue.loc) &&
        issue.loc.at(-1) === "expected_home_space_id",
    )
  );
}

/** Files and ticket attachments share the project's authorized content endpoint. */
export interface ProjectFile {
  id: string;
  /** Older servers omit the revision and only support viewing. */
  revision?: string;
  filename: string;
  title: string;
  description: string;
  kind: "upload" | "artifact";
  type?: "file" | "link";
  link_url?: string | null;
  content_type: string;
  bytes: number;
  ticket_id: string | null;
  user_id: string | null;
  session_id: string | null;
  folder: string;
  created_at: number;
  url: string;
}

export interface ProjectFolder {
  path: string;
  created_at: number;
}

/** Output history remains after a file is deleted. */
export interface TicketAttachment {
  event_id: string;
  position: number;
  user_id: string | null;
  session_id: string | null;
  created_at: number;
  output: {
    file_id?: string;
    filename?: string;
    title?: string;
    description?: string;
    kind?: "upload" | "artifact";
    content_type?: string;
  };
  file: ProjectFile | null;
}

function filePath(projectId: string, fileId: string, rest = "") {
  return projectPath(projectId, `/files/${encodeURIComponent(fileId)}${rest}`);
}

export function listProjectFiles(
  projectId: string,
  after: string | null,
): Promise<Page<ProjectFile>> {
  return request(projectPath(projectId, `/files${query({ after, limit: PAGE })}`));
}

export function listProjectFolders(
  projectId: string,
  after: string | null,
): Promise<Page<ProjectFolder>> {
  return request(projectPath(projectId, `/files/folders${query({ after, limit: PAGE })}`));
}

export function getProjectFile(projectId: string, fileId: string): Promise<ProjectFile> {
  return request(filePath(projectId, fileId));
}

export function listTicketAttachments(
  projectId: string,
  ticketId: string,
  after: string | null,
): Promise<Page<TicketAttachment>> {
  return request(ticketPath(projectId, ticketId, `/attachments${query({ after, limit: PAGE })}`));
}

export function uploadProjectFile(
  projectId: string,
  file: File,
  folder = "",
  ticketId?: string,
  signal?: AbortSignal,
): Promise<ProjectFile> {
  const body = new FormData();
  body.append("file", file);
  body.append("folder", folder);
  return request(
    ticketId ? ticketPath(projectId, ticketId, "/attachments") : projectPath(projectId, "/files"),
    { method: "POST", body, signal },
  );
}

export interface ProjectLinkFields {
  title: string;
  link_url: string;
  description: string;
}

export function saveProjectLink(
  projectId: string,
  fields: ProjectLinkFields & { folder?: string; ticket_id?: string },
): Promise<ProjectFile> {
  return send(projectPath(projectId, "/files/links"), "POST", fields);
}

export function updateProjectLink(
  projectId: string,
  fileId: string,
  fields: ProjectLinkFields,
): Promise<ProjectFile> {
  return send(filePath(projectId, fileId, "/link"), "PATCH", fields);
}

export function moveProjectFile(
  projectId: string,
  fileId: string,
  folder: string,
): Promise<ProjectFile> {
  return send(filePath(projectId, fileId), "PATCH", { folder });
}

export function deleteProjectFile(projectId: string, fileId: string): Promise<unknown> {
  return request(filePath(projectId, fileId), { method: "DELETE" });
}

export function createProjectFolder(projectId: string, path: string): Promise<ProjectFolder> {
  return send(projectPath(projectId, "/files/folders"), "POST", { path });
}

export function deleteProjectFolder(projectId: string, path: string): Promise<unknown> {
  return request(projectPath(projectId, `/files/folders${query({ path })}`), { method: "DELETE" });
}

export function listProjectFileComments(
  projectId: string,
  fileId: string,
  after: string | null,
): Promise<Page<Comment>> {
  return request(filePath(projectId, fileId, `/comments${query({ after, limit: PAGE })}`));
}

export function addProjectFileComment(
  projectId: string,
  fileId: string,
  comment: Pick<Comment, "body" | "start_index" | "end_index" | "anchor_content">,
): Promise<Comment> {
  return send(filePath(projectId, fileId, "/comments"), "POST", comment);
}

export function updateProjectFileComment(
  projectId: string,
  fileId: string,
  commentId: string,
  edit: { body?: string; status?: Comment["status"] },
): Promise<Comment> {
  return send(
    filePath(projectId, fileId, `/comments/${encodeURIComponent(commentId)}`),
    "PATCH",
    edit,
  );
}

export function deleteProjectFileComment(
  projectId: string,
  fileId: string,
  commentId: string,
): Promise<unknown> {
  return request(filePath(projectId, fileId, `/comments/${encodeURIComponent(commentId)}`), {
    method: "DELETE",
  });
}

export function saveProjectFileContent(
  projectId: string,
  fileId: string,
  revision: string,
  text: string,
): Promise<ProjectFile> {
  return request(filePath(projectId, fileId, "/content"), {
    method: "PUT",
    headers: { "If-Match": `"${revision}"` },
    body: text,
  });
}

/** Use the returned Factory URL so permissions and project lifecycle checks remain in force. */
export async function readProjectFileContent(url: string, signal?: AbortSignal): Promise<Blob> {
  const response = await authenticatedFetch(url, { signal });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.blob();
}

/** A Lead edit keeps current kind ids and leaves new ones for the server to assign. */
export interface RoleWorkRules {
  format: 3;
  kinds: { id?: string | null; name: string; start?: { instructions?: string } }[];
  approvals: ApprovalRule[];
}

export type WorkRulesProposalStatus =
  | {
      id: string;
      state: "pending";
      rules: RoleWorkRules;
      reasons: string[];
      changes?: string[];
      base_revision: string;
      stale: boolean;
    }
  | { id: string; state: "accepted" }
  | { id: string; state: "dismissed" }
  | { id: string; state: "replaced" };

function workRulesProposalPath(projectId: string, proposalId: string): string {
  return projectPath(projectId, `/factory/work-rules-proposals/${encodeURIComponent(proposalId)}`);
}

export function getWorkRulesProposalState(
  projectId: string,
  proposalId: string,
): Promise<WorkRulesProposalStatus> {
  return request(workRulesProposalPath(projectId, proposalId));
}

/** Only the project owner, in person, can accept an approval change. */
export function acceptWorkRulesProposal(
  projectId: string,
  proposalId: string,
): Promise<{ accepted: boolean }> {
  return request(`${workRulesProposalPath(projectId, proposalId)}/accept`, { method: "POST" });
}

export function dismissWorkRulesProposal(
  projectId: string,
  proposalId: string,
): Promise<{ dismissed: boolean }> {
  return request(`${workRulesProposalPath(projectId, proposalId)}/dismiss`, { method: "POST" });
}
