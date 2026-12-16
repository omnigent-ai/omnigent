import type { Host } from "@/hooks/useHosts";
import { SANDBOX_HOST_CHOICE } from "@/lib/hostPreferences";
import type { ProjectLaunchDefaults } from "@/lib/projectLaunchPreferences";
import type { LastSandboxRepo } from "@/lib/repoPreferences";
import { sandboxRepoProblem } from "@/lib/sandboxRepositories";

type ProjectPrefillPhase = "location" | "settled";

/** A project's saved repository: a clone URL and an optional branch. */
export interface ProjectRepository {
  url: string;
  branch?: string;
}

/**
 * Read a stored project repository, or `undefined` when the value is not one.
 *
 * Project config is opaque client JSON, so a legacy bare string, a malformed
 * object, or a URL or branch the picker would reject is ignored rather than
 * seeded (a string would crash the composer's `url.trim()`).
 *
 * @param value The raw `config.repository` value, e.g. `{ url: "https://git.example.com/team/app.git" }`.
 * @returns The repository, with a trimmed URL and an absent branch when blank.
 */
export function projectRepository(value: unknown): ProjectRepository | undefined {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return undefined;
  const { url, branch } = value as { url?: unknown; branch?: unknown };
  if (typeof url !== "string" || url.trim() === "") return undefined;
  if (branch !== undefined && typeof branch !== "string") return undefined;
  const trimmedUrl = url.trim();
  const trimmedBranch = branch?.trim() ?? "";
  if (sandboxRepoProblem(trimmedUrl, trimmedBranch) !== null) return undefined;
  return trimmedBranch === "" ? { url: trimmedUrl } : { url: trimmedUrl, branch: trimmedBranch };
}

/**
 * Read a stored project MCP default, or `undefined` when the value is not one.
 *
 * Project config is opaque client JSON, so anything other than a list of
 * service ids reads as no default; non-string entries and repeats are dropped.
 *
 * @param value The raw `config.mcp_registry_services` value, e.g. `["tracker"]`.
 * @returns The service ids in their stored order; `[]` is a default of none.
 */
export function projectMcpRegistryServices(value: unknown): string[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return [...new Set(value.filter((id): id is string => typeof id === "string" && id !== ""))];
}

/**
 * A project's session defaults, as the composer consumes them: its stored
 * config overlaid with how its last session started (withProjectLaunchDefaults).
 * This is the ONLY project-driven prefill source: a set field seeds the
 * composer, and an absent field falls through to the composer's generic
 * defaults (last host / recent workspace / last-used agent).
 *
 * `undefined` means the config is still loading for a project that has one — the
 * machine WAITS in that case so a generic default can't win the race. Pass an
 * empty object `{}` for "no config / nothing to wait for" (a label-only folder
 * with no first-class row, or a genuinely empty config) so the machine settles
 * immediately and the generic defaults take over.
 */
export interface ProjectPrefillConfig {
  hostId?: string;
  workspace?: string;
  agentId?: string;
  /** Opt-in worktree default; only `true` is meaningful (absent = no worktree). */
  useWorktree?: boolean;
  /** Default model for the configured agent's harness. Not seeded by this
   *  machine — the composer's harness-seed effect consumes it directly (it owns
   *  the model slot and would otherwise clobber a machine write). */
  model?: string;
  /** Default reasoning effort for the configured agent; consumed by the same
   *  harness-seed effect as `model`. */
  effort?: string;
  /** Agent the project's last session started with. Unlike `agentId` it is a
   *  hint: it seeds only once the pickable list confirms it still exists. */
  launchAgentId?: string;
  /** Sandbox provider a sandbox project runs on; seeded with the sandbox pick. */
  sandboxProvider?: string;
  /** Repository a project was created with; seeded into a sandbox pick. */
  repository?: ProjectRepository;
  /** MCP registry services to pre-select; unset keeps the picker's remembered
   *  selection. Not seeded by this machine: the composer's MCP seed effect
   *  consumes it, since the MCP selection lives in its own hook. */
  mcpRegistryServices?: string[];
}

/**
 * Overlay how a project's last session started on its stored defaults. The
 * started agent becomes `launchAgentId`; when it is the stored agent and the
 * start recorded its own harness options, those replace the stored model and
 * effort. A started host replaces the stored host and its working directory,
 * and the start's MCP services replace the stored ones.
 */
export function withProjectLaunchDefaults(
  config: ProjectPrefillConfig,
  launch: ProjectLaunchDefaults | null,
): ProjectPrefillConfig {
  if (launch === null) return config;
  const merged = { ...config };
  if (launch.agentId !== undefined) {
    merged.launchAgentId = launch.agentId;
    if (launch.agentId === config.agentId && launch.harnessOptions !== undefined) {
      merged.model = undefined;
      merged.effort = undefined;
    }
  }
  if (launch.hostId !== undefined) {
    merged.hostId = launch.hostId;
    merged.workspace = launch.workspace;
  }
  if (launch.mcpRegistryServices !== undefined) {
    merged.mcpRegistryServices = launch.mcpRegistryServices;
  }
  return merged;
}

export interface ProjectPrefillState {
  /** Project this machine is seeding for; "" = plain visit (starts done). */
  project: string;
  /** Location track: seed host/workspace from config, then settle. */
  phase: ProjectPrefillPhase;
  /** Agent track, independent so a slow agents fetch can't hold up the
   *  location seeding (or the generic defaults gated on "settled"). */
  agentSeeded: boolean;
}

export function initialPrefillState(project: string): ProjectPrefillState {
  const plain = project === "";
  return {
    project,
    phase: plain ? "settled" : "location",
    agentSeeded: plain,
  };
}

/** True once both tracks are done and stepping is a no-op. */
export function prefillDone(state: ProjectPrefillState): boolean {
  return state.phase === "settled" && state.agentSeeded;
}

interface ProjectPrefillInputs {
  hosts: Host[] | undefined;
  /** Pickable agents; undefined = still loading. */
  agents: { id: string }[] | undefined;
  sandboxSelected: boolean;
  /** Whether the server offers managed sandbox hosts. Gates seeding a stored
   *  sandbox default — an OSS server that no longer offers it drops the hint. */
  managedSandboxesEnabled: boolean;
  /** Live host pick; a mid-flight manual switch aborts the config host seeding
   *  so a stored host can't clobber the user's own choice. */
  selectedHostId: string | null;
  /** Last-used agent id from localStorage (readLastAgentId()) — the generic
   *  agent fallback when the config sets none. */
  lastAgentId: string | null;
  /** Stored project defaults (the prefill source). undefined = still loading
   *  (wait); {} = no config / nothing to wait for (settle to generic defaults). */
  config: ProjectPrefillConfig | undefined;
}

interface ProjectPrefillWrites {
  hostId?: string;
  agentId?: string;
  workspace?: string;
  /** Select the managed sandbox as the target (config.hostId was the sandbox
   *  sentinel). Distinct from `hostId` — the sandbox is not a real host id. */
  selectSandbox?: boolean;
  /** Provider to select with the sandbox; the composer falls back to its default
   *  when the stored one is not offered. */
  sandboxProvider?: string;
  /** Repositories the sandbox clones, from the project's saved repository. */
  sandboxRepos?: LastSandboxRepo[];
}

/**
 * One transition. null = keep waiting for data; otherwise the next state
 * plus slot writes to apply (fill-empty-only; the component enforces that).
 * The agent seed and the location phase advance independently, mirroring
 * the data they wait on: agents can lag the host list.
 */
export function projectPrefillStep(
  state: ProjectPrefillState,
  inputs: ProjectPrefillInputs,
): { state: ProjectPrefillState; writes: ProjectPrefillWrites } | null {
  const writes: ProjectPrefillWrites = {};
  let next = state;

  // Config still loading for a project that has one — wait so a generic default
  // can't win the race against a stored default.
  if (inputs.config === undefined) return null;

  // The last start's agent is a hint like the last-used agent: the agent track
  // waits for the pickable list to confirm it, and a missing one falls through.
  const launchAgentId = inputs.config.launchAgentId;
  if (!state.agentSeeded && (launchAgentId == null || inputs.agents !== undefined)) {
    const { agents, lastAgentId, config } = inputs;
    if (launchAgentId != null && agents?.some((a) => a.id === launchAgentId)) {
      next = { ...next, agentSeeded: true };
      writes.agentId = launchAgentId;
    }
    // A blank/whitespace-only stored id is "not configured", not a real agent
    // — fall through to the generic default instead of seeding a value the
    // composer could only surface as "agent unavailable".
    else if (config?.agentId != null && config.agentId.trim() !== "") {
      // A configured agent seeds verbatim, without waiting for (or checking)
      // the picker list — the create API accepts session-scoped agents the
      // caller can read, so absence from the list doesn't mean unusable.
      // Never substitute the last-used agent for a configured one; if the id
      // truly can't be resolved the composer surfaces an explicit
      // "configured agent unavailable" state instead.
      next = { ...next, agentSeeded: true };
      writes.agentId = config.agentId;
    } else if (agents !== undefined) {
      // No configured agent: need the pickable agents to judge whether the
      // last-used agent is still selectable; wait for them.
      next = { ...next, agentSeeded: true };
      if (lastAgentId && agents.some((a) => a.id === lastAgentId)) {
        writes.agentId = lastAgentId;
      }
    }
  }

  const location = locationStep(next, inputs, writes);
  if (location !== null) next = location;

  if (next === state) return null; // both tracks waiting on data
  return { state: next, writes };
}

/** The location track's terminal phase; the generic defaults resume from here. */
function settled(state: ProjectPrefillState): ProjectPrefillState {
  return { ...state, phase: "settled" };
}

/** Seed host (+ workspace) from config, then settle. null = waiting on data. */
function locationStep(
  state: ProjectPrefillState,
  inputs: ProjectPrefillInputs,
  writes: ProjectPrefillWrites,
): ProjectPrefillState | null {
  if (state.phase !== "location") return null;
  const { hosts, selectedHostId, config } = inputs;

  // A stored sandbox default: select the sandbox (gated on the server still
  // offering it), unless the user already picked a host / the sandbox. The
  // sandbox sentinel is never a real host id, so it's handled before the
  // online-host lookup below. Mirrors the composer's last-choice sandbox path.
  if (config?.hostId === SANDBOX_HOST_CHOICE) {
    if (inputs.managedSandboxesEnabled && !inputs.sandboxSelected && selectedHostId === null) {
      writes.selectSandbox = true;
      if (config.sandboxProvider !== undefined) writes.sandboxProvider = config.sandboxProvider;
      if (config.repository !== undefined) {
        writes.sandboxRepos = [
          { url: config.repository.url, branch: config.repository.branch ?? "" },
        ];
      }
    }
    return settled(state);
  }

  // The online check needs the host list — wait for it.
  if (hosts === undefined) return null;

  // Seed the configured host only when it's online (silently dropped
  // otherwise, so an offline default can't set up a create that only fails),
  // and only when the user hasn't already picked a different host / the sandbox.
  const configHostOnline =
    config?.hostId != null &&
    hosts.some((h) => h.host_id === config.hostId && h.status === "online");
  const configHostUsable =
    configHostOnline &&
    !inputs.sandboxSelected &&
    (selectedHostId === null || selectedHostId === config!.hostId);
  if (configHostUsable) writes.hostId = config!.hostId;
  // A configured workspace seeds the field even when the config host is
  // offline (or config names no host) — dropping the hint would let a
  // generic recent path fill in, which can belong to another project.
  // Deliberate tradeoff: the generic default then fills selectedHostId with a
  // DIFFERENT host, so host and workspace can diverge (a path that may not
  // exist there) — accepted over losing the project's workspace hint. Only
  // a sandbox pick or an explicit switch to a different host suppresses it.
  // Without one, the composer's home-fallback fills the field. Any opt-in
  // worktree (config.useWorktree) is handled by a dedicated post-settle
  // effect once the workspace is in place (see NewChatDialog's worktree
  // effect).
  const workspaceUsable =
    config?.workspace != null &&
    !inputs.sandboxSelected &&
    (selectedHostId === null || selectedHostId === config.hostId);
  if (workspaceUsable) writes.workspace = config!.workspace;
  return settled(state);
}
