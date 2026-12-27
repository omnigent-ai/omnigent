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
import { ApiError } from "./apiError";
import { routingRefusal } from "./managerRouting";
import { SLICE_KEY_HEADER } from "./routingKey";
import { apiErrorFromResponse } from "./sessionsApi";

/**
 * Default session settings a project stores, pre-filled into the new-chat
 * composer. All fields optional — an unset key means "no default for this
 * slot". Factory role sessions also use these launch settings.
 */
export interface ProjectConfig {
  /** Default host id, or the sandbox sentinel. */
  host_id?: string;
  /** Managed sandboxes provision their own host and working directory. */
  host_type?: "managed";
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
  /** Harness inherited by Factory role sessions unless the role overrides it. */
  harness?: string;
  /** Default for roles without their own agent or harness. */
  permission_mode?: string;
  /** Default per-turn model routing for Factory role sessions. */
  cost_control?: "on" | "off";
  /** Chosen emoji icon (a unicode grapheme, e.g. "🔥"). Unset → default folder. */
  icon?: string;
  /**
   * The owner muted every session in the project: no notifications, unread
   * dots, or badge counts, as if each were muted. Unset = not muted.
   */
  muted?: boolean;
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
}

/** A first-class project. Mirrors the `ProjectObject` response shape. */
export interface Project {
  id: string;
  name: string;
  /** Owner user id; `null` in single-user / OSS mode. */
  user_id?: string | null;
  created_at?: number;
  updated_at?: number | null;
  /** Stored default session settings; `{}` when the project has none. */
  config?: ProjectConfig;
  /** True when another user owns this Factory project and has shared it with the caller. */
  shared?: boolean;
  /** Owner user id on an authorized shared-project response. */
  owner_id?: string | null;
}

interface ProjectListResponse {
  object: "list";
  data: Project[];
}

async function readError(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as {
      error?: { message?: string };
      message?: string;
      detail?: unknown;
    };
    const detail = typeof body.detail === "string" && body.detail ? body.detail : undefined;
    return body.error?.message ?? body.message ?? detail ?? `${res.status} ${res.statusText}`;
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

/** Stable cache identity for an authorized project lookup by ID. */
export const projectByIdKey = (id: string | null | undefined) => ["projects", "by-id", id] as const;

/** Fetch a single project (including its `config`) by id. 404s if not owned. */
export async function getProject(id: string, signal?: AbortSignal): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, { signal });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Project;
}

/**
 * Create a project, optionally with initial `config` defaults. Rejects with the
 * server's message on a duplicate name (409) so callers can surface it inline.
 *
 * Only the New project button retries a create the rate limiter refused. A
 * create made on demand inside another action, like a move to a new project,
 * fails at once as before, so its delayed retry can't land that action after
 * a newer one.
 */
export async function createProject(
  name: string,
  config?: ProjectConfig,
  factoryEnabled = false,
  { retryRateLimited = false }: { retryRateLimited?: boolean } = {},
): Promise<Project> {
  const res = await authenticatedFetch("/v1/projects", {
    method: "POST",
    retryRateLimited,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      name,
      ...(config ? { config } : {}),
      ...(factoryEnabled ? { factory_enabled: true } : {}),
    }),
  });
  if (!res.ok) throw new ApiError(await readError(res), res.status, null);
  return (await res.json()) as Project;
}

/** Reuse a project found after a create conflict; other failures still reject. */
export async function projectAfterCreateConflict(name: string, error: unknown): Promise<Project> {
  if (!(error instanceof ApiError) || error.status !== 409) throw error;
  const existing = (await listProjects()).find((project) => project.name === name);
  if (!existing) throw error;
  return existing;
}

/** Rename a project (O(1) — members reference the id, not the name string). */
export async function renameProject(id: string, name: string): Promise<Project> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "PATCH",
    retryRateLimited: true,
    // A newer rename supersedes this one's rate-limited retry, which would undo it.
    replaces: `project:${id}:name`,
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
 * Delete a project. Only the container is removed; member sessions are kept
 * (never cascade-deleted). Their `project_id` is left dangling server-side, but
 * the dual-read listing joins against the (now-absent) project, so they surface
 * as unfiled. Returns 404 if not found / not owned.
 * An attempt requires session cleanup; an unavailable rollout refuses deletion.
 */
export async function deleteProject(id: string, attempt?: ProjectDeletionAttempt): Promise<void> {
  const path = `/v1/projects/${encodeURIComponent(id)}${attempt ? "?require_session_cleanup=true" : ""}`;
  const res = attempt
    ? await attempt.request(path, { method: "DELETE" })
    : await authenticatedFetch(path, { method: "DELETE", retryRateLimited: true });
  if (!res.ok) throw await apiErrorFromResponse(res);
}

// Cleanup refusals the server marks retryable pause the attempt instead of failing it.
const RETRYABLE_CLEANUP_CODES = new Set([
  "partly_completed",
  "host_upgrade_required",
  "descendant_stop_required",
]);

export class ProjectCleanupPaused extends Error {
  readonly attempt: ProjectDeletionAttempt;

  constructor(attempt: ProjectDeletionAttempt) {
    super(
      `Cleanup paused with ${attempt.remainingLabel} sessions remaining. Click Delete again to continue.`,
    );
    this.attempt = attempt;
  }
}

/** Counts every action-owned send; partial batches can make only one member of progress. */
export class ProjectDeletionAttempt {
  requests = 0;
  remainingMembers = 0;
  remainingTruncated = false;
  batchSize = 256;
  ticketsRemaining = false;
  // Until begin() loads a summary, only one unconfirmed probe may be sent.
  limit = 1;
  private hasSummary = false;
  private lowestRemaining = 0;
  private stalled = 0;
  private ticketRequests = 0;
  private sliceKey?: string;

  private readonly onProgress?: (remaining: number, truncated?: boolean) => void;

  constructor(onProgress?: (remaining: number, truncated?: boolean) => void) {
    this.onProgress = onProgress;
  }

  begin(fields: Readonly<Record<string, unknown>>): void {
    const members = fields.remaining_members;
    const batch = fields.cleanup_batch_size;
    if (
      typeof members !== "number" ||
      !Number.isSafeInteger(members) ||
      members < 0 ||
      typeof batch !== "number" ||
      !Number.isSafeInteger(batch) ||
      batch < 1 ||
      batch > 256 ||
      typeof fields.tickets_remaining !== "boolean"
    )
      throw new Error("Upgrade the server to use bounded project cleanup.");
    this.hasSummary = true;
    this.remainingMembers = members;
    this.remainingTruncated = fields.remaining_members_truncated === true;
    this.lowestRemaining = members;
    this.batchSize = batch;
    this.ticketsRemaining = fields.tickets_remaining;
    this.limit =
      this.requests +
      1 +
      3 * (this.remainingTruncated ? batch : members) +
      (this.ticketsRemaining ? TICKET_CLEANUP_REQUESTS_PER_CLICK : 0);
    if (!Number.isSafeInteger(this.limit)) throw new Error("Invalid project member count.");
    this.onProgress?.(members, this.remainingTruncated);
  }

  async request(path: string, init: RequestInit, ticket = false): Promise<Response> {
    if (
      this.requests >= this.limit ||
      (ticket && this.ticketRequests >= TICKET_CLEANUP_REQUESTS_PER_CLICK)
    )
      throw new ProjectCleanupPaused(this);
    this.requests++;
    if (ticket) this.ticketRequests++;
    const headers = new Headers(init.headers);
    if (this.sliceKey !== undefined) headers.set(SLICE_KEY_HEADER, this.sliceKey);
    const res = await authenticatedFetch(path, {
      ...init,
      headers,
      redirect: "error",
      retryRouting: false,
      retryRateLimited: false,
    });
    if (res.ok || !this.hasSummary) return res;
    const refusal = await routingRefusal(res, true);
    if (refusal !== null) {
      await this.noProgress();
      this.sliceKey = refusal.slice_key ?? "";
      return this.request(path, init, ticket);
    }
    const error = await apiErrorFromResponse(res);
    if (
      error.status !== 429 &&
      !(
        error.status === 409 &&
        RETRYABLE_CLEANUP_CODES.has(String(error.errorFields.cleanup_code)) &&
        error.retryable
      )
    )
      throw error;
    if (error.errorFields.remaining_members !== undefined)
      await this.observe(
        error.errorFields.remaining_members,
        error.errorFields.remaining_members_truncated,
        false,
        error.retryAfterMs ?? 0,
      );
    else await this.noProgress(error.retryAfterMs ?? 0);
    return this.request(path, init, ticket);
  }

  get remainingLabel(): string {
    return this.remainingTruncated
      ? `more than ${this.remainingMembers - 1}`
      : `${this.remainingMembers}`;
  }

  remaining(value: unknown, truncated: unknown = false): number {
    if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0)
      throw new Error("Invalid session cleanup response.");
    if (truncated !== undefined && typeof truncated !== "boolean")
      throw new Error("Invalid session cleanup response.");
    this.remainingMembers = value;
    this.remainingTruncated = truncated === true;
    this.onProgress?.(value, this.remainingTruncated);
    return value;
  }

  async observe(
    value: unknown,
    truncated: unknown = false,
    _progressed = false,
    minimumDelay = 0,
  ): Promise<void> {
    const remaining = this.remaining(value, truncated);
    if (remaining < this.lowestRemaining) {
      this.lowestRemaining = remaining;
      this.stalled = 0;
      if (minimumDelay > 0) {
        await new Promise<void>((resolve) => {
          setTimeout(resolve, minimumDelay);
        });
      }
    } else {
      await this.noProgress(minimumDelay);
    }
  }

  async noProgress(minimumDelay = 0): Promise<void> {
    this.stalled++;
    if (this.stalled >= 3 || this.requests >= this.limit) throw new ProjectCleanupPaused(this);
    await new Promise<void>((resolve) => {
      setTimeout(resolve, Math.max(minimumDelay, 250 * 2 ** (this.stalled - 1)));
    });
  }
}

/** Resume member cleanup, counting certified routing and rate-limit replays explicitly. */
export async function cleanupProjectSessions(
  id: string,
  attempt: ProjectDeletionAttempt,
): Promise<void> {
  async function cleanupNextBatch(): Promise<void> {
    if (attempt.remainingMembers <= 0) return;
    const res = await attempt.request(`/v1/projects/${encodeURIComponent(id)}/sessions:cleanup`, {
      method: "POST",
    });
    const progress = (await res.json()) as {
      remaining?: unknown;
      remaining_members?: unknown;
      remaining_members_truncated?: unknown;
      progressed?: unknown;
    };
    if (
      typeof progress.remaining !== "boolean" ||
      typeof progress.remaining_members !== "number" ||
      progress.remaining !== progress.remaining_members > 0
    )
      throw new Error("Invalid session cleanup response.");
    await attempt.observe(
      progress.remaining_members,
      progress.remaining_members_truncated,
      progress.progressed === true,
    );
    return cleanupNextBatch();
  }
  return cleanupNextBatch();
}

export interface TicketDeletionProgress {
  deleted: number;
  removed_rows: number;
  remaining: number | "unknown";
}

/** Preview or remove one bounded batch; preview never changes the project. */
export async function deleteProjectTickets(
  id: string,
  dryRun = false,
  attempt?: ProjectDeletionAttempt,
): Promise<TicketDeletionProgress> {
  if (attempt && dryRun) throw new Error("Counted cleanup does not use ticket previews.");
  if (dryRun) {
    const project = await getProject(id);
    // A disabled board can still have tickets. Only a project with no Factory config skips cleanup.
    if (project.config && !Object.hasOwn(project.config, "factory")) {
      return { deleted: 0, removed_rows: 0, remaining: 0 };
    }
  }
  const path = `/v1/projects/${encodeURIComponent(id)}/tickets:delete-all${dryRun ? "?dry_run=true" : ""}`;
  const res = attempt
    ? await attempt.request(path, { method: "POST" }, true)
    : await authenticatedFetch(path, { method: "POST", retryRateLimited: true });
  if (dryRun && res.status === 404) {
    // API-only and bundled-UI servers have different missing-route response bodies.
    const infoResponse = await authenticatedFetch("/v1/info");
    if (infoResponse.ok) {
      const info = await infoResponse.json();
      if (
        typeof info?.accounts_enabled === "boolean" &&
        (info.factory_ticket_cleanup === undefined || info.factory_ticket_cleanup === false)
      ) {
        return { deleted: 0, removed_rows: 0, remaining: "unknown" };
      }
    }
  }
  if (!res.ok) throw new Error(await readError(res));
  const progress = (await res.json()) as TicketDeletionProgress;
  if (
    ![progress.deleted, progress.removed_rows, progress.remaining].every(
      (value) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0,
    )
  ) {
    throw new Error("Invalid ticket cleanup response; the project was not deleted.");
  }
  if (attempt && progress.remaining === 0) attempt.ticketsRemaining = false;
  return progress;
}

// Each request removes up to 5,000 rows (25 batches of 200), so one click clears up to
// 50,000 rows. Larger boards need another click.
const TICKET_CLEANUP_REQUESTS_PER_CLICK = 10;

/** Clear tickets with bounded retries, including tickets spanning several batches. */
export async function clearProjectTickets(
  id: string,
  onProgress?: (remaining: number) => void,
  attempt?: ProjectDeletionAttempt,
): Promise<void> {
  async function clearNextBatch(requests: number): Promise<void> {
    if (!attempt && requests >= TICKET_CLEANUP_REQUESTS_PER_CLICK)
      throw new Error(
        "Ticket cleanup is incomplete. The project was not deleted. Click Delete again to continue.",
      );
    // Each cleanup request must finish before the next one starts.
    const progress = await deleteProjectTickets(id, false, attempt);
    if (progress.remaining === "unknown") {
      throw new Error("Ticket cleanup is unavailable on this server.");
    }
    onProgress?.(progress.remaining);
    if (progress.remaining === 0) return;
    return clearNextBatch(requests + 1);
  }
  return clearNextBatch(0);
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
