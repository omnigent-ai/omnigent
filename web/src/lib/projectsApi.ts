// Typed client for the `/v1/projects` first-class projects CRUD
// (`omnigent/server/routes/projects.py`). Projects are owner-private
// containers that group sessions and exist independently of their members —
// so they can be empty, renamed, and deleted without touching sessions.
//
// Session→project membership lives on the session, not here: file/unfile a
// session with `PATCH /v1/sessions/{id}` `{ project_id }` (see sessionsApi).
//
// All requests go through the existing Vite `/v1` proxy. TS surface is
// camelCase-friendly, but the project shape is already flat snake_case-free
// (`id`, `name`), so no boundary conversion is needed.

import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

/**
 * Default session settings a project stores, pre-filled into the new-chat
 * composer. All fields optional — an unset key means "no default for this
 * slot". Creation uses these choices for the Lead; later sessions prefill from them.
 */
export interface ProjectConfig {
  /** People besides the owner whose own `product-ok` approves others' features. Owner-only. */
  product_approvers?: string[];
  /** Projects whose Lead may read this board's tickets, comments and stages. Owner-only. */
  board_readers?: string[];
  /**
   * Personas whose sessions may set or clear `approved`; unset means the one named
   * Reviewer. A single stored ID reads as a list of one. Owner-only.
   */
  reviewer_identities?: string[] | string;
  /** Default host id, or the sandbox sentinel. */
  host_id?: string;
  /** Default working directory / repo path on that host. */
  workspace?: string;
  /**
   * Repository the project was created with. A connected-host project has it
   * checked out at `workspace`; a sandbox project clones it into each new session.
   */
  repository?: { url: string; branch?: string };
  /** Sandbox provider a sandbox project runs on, e.g. "modal". */
  sandbox_provider?: string;
  /** Default agent id for new sessions. */
  agent_id?: string;
  /** Per-session harness override for a configurable agent. */
  harness?: string;
  /** Chosen emoji icon (a unicode grapheme, e.g. "🔥"). Unset → default folder. */
  icon?: string;
  /** ID of the HTML project file the project opens on, in place of its board. Owner or Lead. */
  home_page?: string;
  /**
   * Per-project worktree default. When `true`, a new session in a git workspace
   * starts in a fresh randomly-named worktree; when `false`, it starts directly
   * in the workspace. Both are meaningful: a set value overrides the user-global
   * "always use a worktree" default (Settings › Git). An unset key falls through
   * to that global default.
   */
  use_worktree?: boolean;
  /**
   * Default base branch a new worktree forks from, pre-filled into the
   * composer's base-branch field. Takes precedence over the user-global default
   * (Settings › Git); an unset key falls through to that global default. Blank
   * is never stored (treated the same as unset).
   */
  base_branch?: string;
  /**
   * Default model for new sessions when the default agent is a native coding
   * harness with a model choice (e.g. Claude Code's version-agnostic "opus"
   * alias, or a Codex model id resolved on the host). Only meaningful
   * alongside an `agent_id` whose harness takes a model override; unset =
   * the harness's own configured default.
   */
  model?: string;
  /**
   * Default reasoning effort for new sessions with the default agent (e.g.
   * `"high"`), from that harness's ladder; Codex validates it against the
   * model's ladder. Unset = the harness's own configured effort.
   */
  effort?: string;
  /** Agent memory for the project's roles; on unless `enabled` is false. People only. */
  memory?: { enabled?: boolean };
  /** A daily memory review for each role, on top of agent memory. People only. */
  memory_review?: { enabled?: boolean; hours?: number; idle_minutes?: number };
}

/** A first-class project. Mirrors the `ProjectObject` response shape. */
export interface Project {
  id: string;
  name: string;
  main_session_id?: string | null;
  main_session_state?: "absent" | "missing" | "archived" | "active" | "unavailable";
  /** @deprecated Read-only compatibility with servers before 0.25.0. */
  orchestrator_session_id?: string | null;
  /** Owner user id; `null` in single-user / OSS mode. */
  user_id?: string | null;
  created_at?: number;
  updated_at?: number | null;
  /** Stored default session settings; `{}` when the project has none. */
  config?: ProjectConfig;
  /** Owner-written guidance loaded into every project session; `null` when unset. */
  mandate?: string | null;
  /** Proposed mandate additions awaiting the owner, oldest first. */
  mandate_proposals?: MandateProposal[];
  /**
   * The project's charter for people (mission, scope, out of scope, how we'll know
   * it's working, starting roster); `null` when unset. Only the owner or Lead edits it.
   */
  description?: string | null;
  /** The owning user; `null` in single-user mode. */
  owner_user_id?: string | null;
  /** True when another user owns the project and shared it with the caller. */
  shared?: boolean;
  /** The owner's chosen router persona (`"orchestrator"` is the Lead); `null` = default. */
  router_identity_id?: string | null;
  /** Whether the owner removed the built-in Lead persona. */
  lead_removed?: boolean;
  /** Who receives ticket events, digests and escalations now, after fallbacks. */
  router?: { identity_id: string; name: string } | null;
}

/** The Lead's identity id; it keeps its original value so stored links stay valid. */
export const LEAD_IDENTITY_ID = "orchestrator";

/** `manager` may also invite and remove ordinary members; only the owner sets it. */
export type ProjectShareRole = "member" | "manager";

/** A user a project is shared with; members read and write everything in it. */
export interface ProjectShare {
  user_id: string;
  created_at: number;
  created_by?: string | null;
  role?: ProjectShareRole;
}

export interface ProjectShareList {
  owner_user_id: string | null;
  /** The caller's own role; absent from older servers. */
  viewer_role?: "owner" | ProjectShareRole | null;
  data: ProjectShare[];
}

function sharesPath(projectId: string, userId?: string): string {
  const base = `/v1/projects/${encodeURIComponent(projectId)}/shares`;
  return userId === undefined ? base : `${base}/${encodeURIComponent(userId)}`;
}

/** List the users a project is shared with. Any member may read it. */
export async function listProjectShares(projectId: string): Promise<ProjectShareList> {
  const res = await authenticatedFetch(sharesPath(projectId));
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectShareList;
}

/** Share a project with another user by their sign-in ID. The owner or a Manager. */
export async function shareProject(
  projectId: string,
  userId: string,
  role: ProjectShareRole = "member",
): Promise<ProjectShare> {
  const res = await authenticatedFetch(sharesPath(projectId), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(role === "member" ? { user_id: userId } : { user_id: userId, role }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectShare;
}

/** Make a member a Manager or back. Owner-only. */
export async function setProjectShareRole(
  projectId: string,
  userId: string,
  role: ProjectShareRole,
): Promise<ProjectShare> {
  const res = await authenticatedFetch(sharesPath(projectId, userId), {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ role }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectShare;
}

/** Revoke a user's share. The owner, or a Manager for an ordinary member. */
export async function revokeProjectShare(projectId: string, userId: string): Promise<void> {
  const res = await authenticatedFetch(sharesPath(projectId, userId), { method: "DELETE" });
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/** What becomes of an ownership offer. */
export type ProjectTransferStatusValue =
  "offered" | "accepted" | "declined" | "withdrawn" | "expired";

/** What must change before the recipient can accept: their own host, or a new name. */
export type ProjectTransferBlocker = "no_host" | "name_taken";

/** An owner's offer to hand a project to one of its members. */
export interface ProjectTransfer {
  id: string;
  project_id: string;
  from_user_id: string;
  to_user_id: string;
  /** What the old owner becomes on acceptance. */
  old_owner_role: "manager" | "leave";
  keep_old_owner_approver: boolean;
  status: ProjectTransferStatusValue;
  created_at: number;
  expires_at: number;
  resolved_at?: number | null;
  resolved_by?: string | null;
  /** What the handover moved and paused, once accepted. */
  summary?: Record<string, unknown>;
}

/** The open offer for the caller (its owner or its recipient), or `null`. */
export interface ProjectTransferState {
  project_id: string;
  transfer: ProjectTransfer | null;
  accept_blockers: ProjectTransferBlocker[];
}

function transferPath(projectId: string, suffix = ""): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/transfer${suffix}`;
}

async function transferState(res: Response): Promise<ProjectTransferState> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectTransferState;
}

/** The project's open ownership offer, visible only to its owner and its recipient. */
export async function getProjectTransfer(projectId: string): Promise<ProjectTransferState> {
  return transferState(await authenticatedFetch(transferPath(projectId)));
}

/** Offer the project to one of its members. The owner, in person, only. */
export async function offerProjectTransfer(
  projectId: string,
  offer: {
    user_id: string;
    old_owner_role: "manager" | "leave";
    keep_old_owner_approver: boolean;
  },
): Promise<ProjectTransferState> {
  return transferState(
    await authenticatedFetch(transferPath(projectId), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(offer),
    }),
  );
}

/**
 * Withdraw an offer (its owner), or decline or accept it (its recipient). Accepting
 * takes a new name when the recipient already has a project with this one's name.
 */
export async function resolveProjectTransfer(
  projectId: string,
  transferId: string,
  action: "withdraw" | "decline" | "accept",
  newName?: string,
): Promise<ProjectTransferState> {
  const path = transferPath(projectId, `/${encodeURIComponent(transferId)}/${action}`);
  return transferState(
    await authenticatedFetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(newName ? { new_name: newName } : {}),
    }),
  );
}

/** A proposed addition to a project's mandate; it applies only once the owner accepts it. */
export interface MandateProposal {
  id: string;
  text: string;
  created_at: number;
  /** The proposing session, or `null` when the owner proposed it. */
  session_id?: string | null;
  /** `append` adds `text`; the others replace a section (blank `text` deletes it) or everything. */
  mode?: "append" | "replace_section" | "replace_all";
  /** The heading title a `replace_section` proposal targets. */
  section?: string | null;
  /** The mandate text accepting it would remove; `null` when its section is gone. */
  current_text?: string | null;
  /** The text it replaces changed since it was proposed, so it can't be accepted. */
  stale?: boolean;
}

/** Most UTF-8 bytes a mandate may hold; mirrors `PROJECT_MANDATE_MAX_BYTES` on the server. */
export const PROJECT_MANDATE_MAX_BYTES = 32_000;
/** Above this size the mandate dialog notes that every project session pays for it. */
export const PROJECT_MANDATE_LARGE_BYTES = 16_000;

/** Most UTF-8 bytes a description may hold; mirrors `PROJECT_DESCRIPTION_MAX_BYTES`. */
export const PROJECT_DESCRIPTION_MAX_BYTES = 8_000;

interface ProjectListResponse {
  object: "list";
  data: Project[];
}

async function readError(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { error?: { message?: string }; message?: string };
    return body.error?.message ?? body.message ?? `${res.status} ${res.statusText}`;
  } catch {
    return `${res.status} ${res.statusText}`;
  }
}

/** List the caller's projects in their preferred display order. */
export async function listProjects(): Promise<Project[]> {
  const res = await authenticatedFetch("/v1/projects");
  if (!res.ok) throw new Error(await readError(res));
  const body = (await res.json()) as ProjectListResponse;
  return body.data;
}

/** Fetch a single project (including its `config`) by id. 404s if not owned. */
export async function getProject(id: string): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Project;
}

/**
 * Create a project, optionally with initial `config` defaults. Rejects with the
 * server's message on a duplicate name (409) so callers can surface it inline.
 */
export async function createProject(
  name: string,
  config?: ProjectConfig,
  idempotencyKey?: string,
  description?: string,
): Promise<Project> {
  const res = await authenticatedFetch("/v1/projects", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {}),
    },
    body: JSON.stringify({
      name,
      ...(config ? { config } : {}),
      ...(description?.trim() ? { description } : {}),
    }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Project;
}

/** Rename a project (O(1) — members reference the id, not the name string). */
export async function renameProject(id: string, name: string): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Project;
}

/**
 * Replace a project's stored `config` defaults. Passing `{}` clears them
 * (the server treats `{}` as "clear", distinct from omitting the field, which
 * leaves config unchanged). Only `config` is sent, so the name is untouched.
 */
/** One other project whose Lead read this board in the audit window. */
export interface BoardReadAuditEntry {
  project_id: string;
  /** Null when the viewer can't see the reading project. */
  project_name: string | null;
  reads: number;
  actions: Record<string, number>;
  last_read_at: number;
}

export interface BoardReadAudit {
  since: number;
  /** False when the server records no usage events, so no reads can happen. */
  recording: boolean;
  data: BoardReadAuditEntry[];
}

/** Which other projects' Leads read this board in the last day. */
export async function getBoardReadAudit(id: string): Promise<BoardReadAudit> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/board-reads/audit`);
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as BoardReadAudit;
}

export async function updateProjectConfig(id: string, config: ProjectConfig): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ config }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Project;
}

/**
 * Owner-only: choose who receives routed events and remove or restore the Lead.
 * `router_identity_id: null` is the default (the Lead, else the first persona).
 */
export async function setProjectRouting(
  id: string,
  routing: { router_identity_id: string | null; lead_removed: boolean },
): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}/routing`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(routing),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Project;
}

/** Replace a project's mandate; blank text clears it. Only `mandate` is sent. */
export async function updateProjectMandate(id: string, mandate: string): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mandate }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Project;
}

/** Replace a project's description (charter for people); blank clears it. Owner-only. */
export async function updateProjectDescription(id: string, description: string): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ description }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Project;
}

function mandateProposalPath(projectId: string, proposalId: string): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/mandate/proposals/${encodeURIComponent(proposalId)}`;
}

/** Append a pending proposal to the mandate. */
export async function acceptMandateProposal(
  projectId: string,
  proposalId: string,
): Promise<Project> {
  const res = await authenticatedFetch(`${mandateProposalPath(projectId, proposalId)}/accept`, {
    method: "POST",
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Project;
}

/** Drop a pending proposal without changing the mandate. */
export async function dismissMandateProposal(
  projectId: string,
  proposalId: string,
): Promise<Project> {
  const res = await authenticatedFetch(mandateProposalPath(projectId, proposalId), {
    method: "DELETE",
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Project;
}

/** New persona text for a role, or a new Lead charter; it applies once the owner accepts it. */
export interface IdentityProposal {
  id: string;
  /** The role's id, or `"orchestrator"` for the Lead's charter. */
  identity_id: string;
  /** The role's current name, `"Lead"` for the charter, or `null` once the role is gone. */
  identity_name: string | null;
  /** The proposed full text. */
  instructions: string;
  /** The live text it would replace, or `null` once the role is gone. */
  current_instructions: string | null;
  reason: string;
  /** The live text changed since it was proposed, or its role is gone: it can only be dismissed. */
  stale: boolean;
  created_at: number;
  /** Who proposed it, for display: a role's name, "Lead", "an agent" or a person's sign-in. */
  proposed_by: string | null;
  session_id: string | null;
  ticket_id: string | null;
}

function identityProposalsPath(projectId: string): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/identities/proposals`;
}

/** Pending persona and Lead-charter proposals, oldest first. */
export async function listIdentityProposals(projectId: string): Promise<IdentityProposal[]> {
  const res = await authenticatedFetch(identityProposalsPath(projectId));
  if (!res.ok) throw new Error(await readError(res));
  return ((await res.json()) as { data: IdentityProposal[] }).data;
}

/** Apply a pending proposal to its role or the Lead's charter (the owner only). */
export async function acceptIdentityProposal(projectId: string, proposalId: string) {
  const res = await authenticatedFetch(
    `${identityProposalsPath(projectId)}/${encodeURIComponent(proposalId)}/accept`,
    { method: "POST" },
  );
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as { id: string; identity_id: string; accepted: boolean };
}

/** Drop a pending proposal without changing anything (the owner only). */
export async function dismissIdentityProposal(projectId: string, proposalId: string) {
  const res = await authenticatedFetch(
    `${identityProposalsPath(projectId)}/${encodeURIComponent(proposalId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as { id: string; identity_id: string; accepted: boolean };
}

/** One role a setup proposal would hire. */
export interface SetupRole {
  name: string;
  summary: string;
  instructions: string;
  scope: { owns: string[]; excludes: string[] } | null;
}

/** The Lead's proposed project setup, waiting for the owner to apply or dismiss it. */
export interface SetupProposal {
  id: string;
  reason: string;
  roles: SetupRole[];
  description: string | null;
  mandate: string | null;
  stages: {
    stages: { id: string; name: string; instructions?: string | null; is_complete?: boolean }[];
  } | null;
  /** Parts whose current text changed since the Lead proposed them; they can't be applied. */
  stale: ("description" | "mandate" | "stages")[];
  created_at: number;
  proposed_by: { user_id: string | null; session_id: string | null };
}

/** Which parts the owner applies, and their edits to proposed personas, by role name. */
export interface ApplySetupInput {
  description?: boolean;
  mandate?: boolean;
  stages?: boolean;
  roles?: string[];
  instructions?: Record<string, string>;
  /** The owner's new name for a proposed role, by its proposed name. */
  names?: Record<string, string>;
  /** The owner's own wording for a part, applied as written. */
  description_text?: string;
  mandate_text?: string;
  stages_document?: NonNullable<SetupProposal["stages"]>;
}

/** What happened to one part or role when the owner applied a setup. */
export interface SetupApplyResult {
  item: "description" | "mandate" | "stages" | "role";
  name?: string;
  status: "applied" | "skipped" | "stale" | "failed";
  detail?: string;
  identity_id?: string;
  /** A role the owner renamed: the name the Lead proposed. */
  proposed_name?: string;
  persona_edited?: boolean;
  /** A part applied in the owner's own wording. */
  edited?: boolean;
}

function setupProposalsPath(projectId: string): string {
  return `/v1/projects/${encodeURIComponent(projectId)}/setup/proposals`;
}

/** The project's pending setup proposal, or `null` when it has none. */
export async function getSetupProposal(projectId: string): Promise<SetupProposal | null> {
  const res = await authenticatedFetch(setupProposalsPath(projectId));
  if (!res.ok) throw new Error(await readError(res));
  return ((await res.json()) as { data: SetupProposal[] }).data[0] ?? null;
}

/** Apply the chosen parts of a pending setup (the owner only, in person). */
export async function applySetupProposal(
  projectId: string,
  proposalId: string,
  input: ApplySetupInput,
) {
  const res = await authenticatedFetch(
    `${setupProposalsPath(projectId)}/${encodeURIComponent(proposalId)}/apply`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
  );
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as {
    id: string;
    results: SetupApplyResult[];
    applied: number;
    failed: number;
    /** Whether the proposing session (or the router) was told; absent on older servers. */
    notified?: boolean;
  };
}

/** What another project can copy of this one; the Lead's charter, chats and tickets never. */
export interface TeamPack {
  source: { project_id: string; name: string };
  roles: SetupRole[];
  stages: SetupProposal["stages"];
  mandate: string | null;
  description: string | null;
}

/** A project's copyable team, for its owner or members. */
export async function getTeamPack(projectId: string): Promise<TeamPack> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(projectId)}/team-pack`);
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as TeamPack;
}

/** Which parts of another project's team to copy into this one's setup proposal. */
export interface ImportSetupInput {
  source_project_id: string;
  roles?: string[];
  stages?: boolean;
  mandate?: boolean;
  description?: boolean;
}

/** Copy another project's team into a setup proposal for the owner to review (owner only). */
export async function importSetupProposal(projectId: string, input: ImportSetupInput) {
  const res = await authenticatedFetch(`${setupProposalsPath(projectId)}/import`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as SetupProposal & { skipped_roles: string[] };
}

/** Which parts of a pending setup the owner rejects, with an optional note for the Lead. */
export interface RejectSetupInput {
  description?: boolean;
  mandate?: boolean;
  stages?: boolean;
  roles?: string[];
  note?: string;
}

/** Drop the chosen parts of a pending setup and tell the Lead (the owner only, in person). */
export async function rejectSetupProposal(
  projectId: string,
  proposalId: string,
  input: RejectSetupInput,
) {
  const res = await authenticatedFetch(
    `${setupProposalsPath(projectId)}/${encodeURIComponent(proposalId)}/reject`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    },
  );
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as { id: string; rejected: string[]; notified: boolean };
}

/** Drop a pending setup without changing anything (the owner only). */
export async function dismissSetupProposal(projectId: string, proposalId: string) {
  const res = await authenticatedFetch(
    `${setupProposalsPath(projectId)}/${encodeURIComponent(proposalId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as { id: string; dismissed: boolean };
}

/** Lifecycle of an identity's active session; `busy` means a turn is in flight. */
export type ProjectIdentitySessionState =
  "absent" | "missing" | "archived" | "idle" | "busy" | "active" | "unavailable";

/**
 * A named persistent role in a project, such as a PM. The built-in
 * Lead is listed first with `builtin: true` (unless the owner removed it) and
 * cannot be edited here.
 */
/** A live branch of a role: a side chat for one thread of its work, numbered per role. */
export interface ProjectIdentityBranch {
  session_id: string;
  number: number;
  title: string | null;
  last_activity_at: number;
  busy?: boolean;
  /** Its working state awaits the role's merge decision; it leaves the Team once decided. */
  merging?: boolean;
}

export interface ProjectIdentity {
  id: string;
  project_id: string;
  name: string;
  builtin: boolean;
  instructions: string;
  agent_id: string | null;
  model: string | null;
  effort: string | null;
  active_session_id: string | null;
  active_session_state: ProjectIdentitySessionState;
  /** The agent session that created it; `null` or absent when the owner did. */
  created_by_session_id?: string | null;
  /** The role's own copy of its base agent, once a session has made it. */
  project_agent_id?: string | null;
  /** Whether it receives the project's routed events (one entry at most). */
  router?: boolean;
  /** Its live branches, oldest first; absent on servers that predate them. */
  branches?: ProjectIdentityBranch[];
}

/** Fields an owner edits; an empty string clears `agent_id`, `model` or `effort`. */
export interface ProjectIdentityInput {
  name?: string;
  instructions?: string;
  agent_id?: string;
  model?: string;
  effort?: string;
}

/** Most UTF-8 bytes a persona may hold; mirrors the server bound. */
export const PROJECT_IDENTITY_INSTRUCTIONS_MAX_BYTES = 8_000;

function identitiesPath(projectId: string, identityId?: string): string {
  const base = `/v1/projects/${encodeURIComponent(projectId)}/identities`;
  return identityId ? `${base}/${encodeURIComponent(identityId)}` : base;
}

/** List the project's identities, the built-in Lead first. */
export async function listProjectIdentities(projectId: string): Promise<ProjectIdentity[]> {
  const res = await authenticatedFetch(identitiesPath(projectId));
  if (!res.ok) throw await apiErrorFromResponse(res);
  return ((await res.json()) as { data: ProjectIdentity[] }).data;
}

export async function createProjectIdentity(
  projectId: string,
  input: ProjectIdentityInput,
): Promise<ProjectIdentity> {
  const res = await authenticatedFetch(identitiesPath(projectId), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectIdentity;
}

export async function updateProjectIdentity(
  projectId: string,
  identityId: string,
  input: ProjectIdentityInput,
): Promise<ProjectIdentity> {
  const res = await authenticatedFetch(identitiesPath(projectId, identityId), {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectIdentity;
}

/** A role the Lead or the owner retired; the owner can restore it. */
export interface RetiredProjectRole {
  id: string;
  name: string;
  retired_at: number | null;
  retired_by: "lead" | "owner" | null;
  reason: string | null;
  /** Live roles, the Lead included, whose instructions still name this one. */
  named_by?: { id: string; name: string }[];
}

/** The project's retired roles, most recently retired first. */
export async function listRetiredProjectRoles(projectId: string): Promise<RetiredProjectRole[]> {
  const res = await authenticatedFetch(identitiesPath(projectId));
  if (!res.ok) throw await apiErrorFromResponse(res);
  return ((await res.json()) as { retired?: RetiredProjectRole[] }).retired ?? [];
}

/** Bring a retired role back with its persona and agent. Owner only. */
export async function restoreProjectIdentity(
  projectId: string,
  identityId: string,
): Promise<ProjectIdentity> {
  const res = await authenticatedFetch(`${identitiesPath(projectId, identityId)}/restore`, {
    method: "POST",
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as ProjectIdentity;
}

export async function deleteProjectIdentity(projectId: string, identityId: string): Promise<void> {
  const res = await authenticatedFetch(identitiesPath(projectId, identityId), {
    method: "DELETE",
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
}

/**
 * Open an identity's session: its live one, or a new one when it has none.
 * `expectedSessionId` is the session the caller saw, so double clicks never
 * start two sessions for one identity.
 */
export async function openProjectIdentitySession(
  projectId: string,
  identityId: string,
  expectedSessionId: string | null,
): Promise<{ session_id: string; created: boolean }> {
  const res = await authenticatedFetch(`${identitiesPath(projectId, identityId)}/session`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ expected_session_id: expectedSessionId }),
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as { session_id: string; created: boolean };
}

/**
 * Delete a project. Only the container is removed; member sessions are kept
 * (never cascade-deleted). Their `project_id` is left dangling server-side, but
 * the dual-read listing joins against the (now-absent) project, so they surface
 * as unfiled. Returns 404 if not found / not owned.
 */
export async function deleteProject(id: string): Promise<void> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "DELETE",
  });
  if (!res.ok) throw new Error(await readError(res));
}

export interface ProjectOrder {
  ordered_project_ids: string[] | null;
  sort_mode: "alphabetical" | "manual";
}

export async function getProjectOrder(): Promise<ProjectOrder> {
  const res = await authenticatedFetch("/v1/projects/order");
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as ProjectOrder;
}

export async function saveProjectOrder(ids: string[] | null): Promise<ProjectOrder> {
  const res = await authenticatedFetch("/v1/projects/order", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ordered_project_ids: ids }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as ProjectOrder;
}
