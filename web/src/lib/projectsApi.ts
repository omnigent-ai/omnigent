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

/** Delete the container. A members_remaining refusal leaves sessions untouched.
 * Callers preview and confirm before cleanupProjectSessions, then retry DELETE. */
export async function deleteProject(id: string): Promise<void> {
  const res = await authenticatedFetch(`/v1/projects/${encodeURIComponent(id)}`, {
    method: "DELETE",
    retryRateLimited: true,
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
}

export interface ProjectSessionCleanupBudget {
  requests: number;
}

/** Count working Factory members; distinguish older servers from Factory-off projects. */
export async function previewProjectSessionCleanup(
  id: string,
): Promise<number | "unknown" | "unsupported" | null> {
  let after: string | undefined;
  let working = 0;
  let uncertain = false;
  for (let page = 0; page < 20; page++) {
    const query = after ? `?after=${encodeURIComponent(after)}` : "";
    // Each cursor comes from the preceding page.
    // oxlint-disable-next-line no-await-in-loop
    const response = await authenticatedFetch(
      `/v1/projects/${encodeURIComponent(id)}/sessions:cleanup-preview${query}`,
    );
    if (response.status === 404 || response.status === 405) return "unsupported";
    if (!response.ok) {
      // oxlint-disable-next-line no-await-in-loop
      const error = await apiErrorFromResponse(response);
      if (error.status === 409 && error.errorFields.cleanup_code === "factory_off") return null;
      throw error;
    }
    // oxlint-disable-next-line no-await-in-loop
    const progress = (await response.json()) as {
      working?: unknown;
      uncertain?: unknown;
      next_after?: unknown;
    };
    if (
      typeof progress.working !== "number" ||
      !Number.isSafeInteger(progress.working) ||
      progress.working < 0 ||
      typeof progress.uncertain !== "boolean" ||
      (progress.next_after !== null &&
        (typeof progress.next_after !== "string" ||
          !progress.next_after ||
          progress.next_after <= (after ?? "")))
    )
      throw new Error("Invalid session cleanup preview.");
    working += progress.working;
    uncertain ||= progress.uncertain;
    if (progress.next_after === null) return uncertain ? "unknown" : working;
    after = progress.next_after as string;
  }
  throw new Error("Session cleanup preview is incomplete. Retry deleting the project.");
}

/** Clean up Factory sessions; false asks the caller to use session PATCHes. */
export async function cleanupProjectSessions(
  id: string,
  budget: ProjectSessionCleanupBudget = { requests: 0 },
): Promise<boolean> {
  let sliceKey: string | undefined;
  const routesTried = new Set<string>();
  while (budget.requests < CLEANUP_REQUESTS_PER_CLICK) {
    if (budget.requests > 0) {
      // oxlint-disable-next-line no-await-in-loop
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 250 * budget.requests);
      });
    }
    budget.requests++;
    // Every batch must commit before another request can resume it.
    // oxlint-disable-next-line no-await-in-loop
    const res = await authenticatedFetch(
      `/v1/projects/${encodeURIComponent(id)}/sessions:cleanup`,
      {
        method: "POST",
        headers: sliceKey === undefined ? undefined : { [SLICE_KEY_HEADER]: sliceKey },
        retryRouting: false,
        retryRateLimited: true,
      },
    );
    if (!res.ok) {
      // A host can move between batches. Replay only a refusal issued before any writes.
      // oxlint-disable-next-line no-await-in-loop
      const refusal = await routingRefusal(res, true);
      if (refusal !== null) {
        const nextKey = refusal.slice_key ?? "";
        if (nextKey === sliceKey || routesTried.has(nextKey))
          throw new Error("The session host changed. Retry deleting the project to continue.");
        routesTried.add(nextKey);
        sliceKey = nextKey;
        continue;
      }
      // oxlint-disable-next-line no-await-in-loop
      const error = await apiErrorFromResponse(res);
      if (
        error.status === 409 &&
        error.errorFields.cleanup_code === "partly_completed" &&
        error.retryable === true
      )
        continue;
      if (
        error.status === 404 ||
        (error.status === 409 &&
          error.code === "conflict" &&
          error.errorFields.cleanup_code === "factory_off")
      )
        return false;
      throw error;
    }
    // oxlint-disable-next-line no-await-in-loop
    const progress = (await res.json()) as { remaining?: unknown };
    if (typeof progress.remaining !== "boolean")
      throw new Error("Invalid session cleanup response.");
    if (!progress.remaining) return true;
    routesTried.clear();
  }
  throw new Error("Session cleanup is incomplete. Retry deleting the project to continue.");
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
): Promise<TicketDeletionProgress> {
  if (dryRun) {
    const project = await getProject(id);
    // A disabled board can still have tickets. Only a project with no Factory config skips cleanup.
    if (project.config && !Object.hasOwn(project.config, "factory")) {
      return { deleted: 0, removed_rows: 0, remaining: 0 };
    }
  }
  const res = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(id)}/tickets:delete-all${dryRun ? "?dry_run=true" : ""}`,
    // A refused batch wasn't taken, so sending it again can't delete twice.
    { method: "POST", retryRateLimited: true },
  );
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
  return progress;
}

// Bound member and ticket cleanup requests per click. Ticket requests remove up to
// 5,000 rows each, so one click clears at most 50,000 ticket rows.
const CLEANUP_REQUESTS_PER_CLICK = 10;

/** Clear tickets with bounded retries, including tickets spanning several batches. */
export async function clearProjectTickets(
  id: string,
  onProgress?: (remaining: number) => void,
): Promise<void> {
  for (let request = 0; request < CLEANUP_REQUESTS_PER_CLICK; request++) {
    // Each cleanup request must finish before the next one starts.
    // oxlint-disable-next-line no-await-in-loop
    const progress = await deleteProjectTickets(id);
    if (progress.remaining === "unknown") {
      throw new Error("Ticket cleanup is unavailable on this server.");
    }
    onProgress?.(progress.remaining);
    if (progress.remaining === 0) return;
  }
  throw new Error(
    "Ticket cleanup is incomplete. The project was not deleted. Click Delete again to continue.",
  );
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
