import { useQueries, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useMemo } from "react";
import { useOptionalMineSessions, useSidebarData } from "./useSidebarData";
import { authenticatedFetch } from "@/lib/identity";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { agentRootName } from "@/lib/forkHarness";
import {
  capitalizeAgentName,
  useAcpHarnessIds,
  useHarnessLabels,
  type HarnessCatalog,
} from "@/lib/agentLabels";
import {
  NATIVE_CODING_AGENTS,
  nativeCodingAgentForAvailableAgent,
  type NativeCodingAgentSpec,
} from "@/lib/nativeCodingAgents";
import type { SkillSummary } from "@/lib/types";

export interface AvailableAgent {
  id: string;
  name: string;
  display_name: string;
  description: string | null;
  // Harness/kind from GET /v1/agents, e.g. "codex", "codex-native",
  // "claude-native", or "claude-sdk". null when the server couldn't load
  // the agent's spec. Lets the picker recognise Codex vs Claude agents
  // by kind rather than by name slug.
  harness: string | null;
  // Skills bundled in the agent spec (name + one-line description).
  // Shown while discovery loads; the skills endpoint returns the effective catalog.
  // Empty on older servers without the field.
  skills: SkillSummary[];
  // Server-seeded built-in (deterministic, name-derived id) vs a
  // user-registered template. Only set on catalog rows from GET /v1/agents;
  // omitted on session-derived agents and on older servers without the field
  // (where a missing value is treated as protected, preserving prior
  // shadow-everything behavior). The picker protects seeded built-ins from a
  // same-named `omnigent run` upload, but lets a newer upload supersede a
  // user-registered template (builtin === false).
  builtin?: boolean;
  // True when the server declares this agent's harness generic-ACP (harness
  // catalog ``integration_mode === "acp-subprocess"``) — a builtin ACP CLI row
  // (devin / grok) or a user-configured ``acp:<slug>`` agent. Stamped on by
  // {@link useAvailableAgents}; absent until the catalog loads and on servers
  // that don't report capabilities, where grouping falls back to the id
  // heuristic in ``agentGrouping``.
  acpHarness?: boolean;
  // Creation epoch of a catalog agent — recency signal for same-name
  // supersession. Deliberately NOT updated_at: `--agent` re-registration
  // rewrites a template's bundle on every server restart (non-reproducible
  // tar), bumping updated_at/version for unchanged content — which would let
  // a restarted template spuriously beat a newer upload. created_at is
  // immutable, so it is the stable signal. Omitted on older servers.
  created_at?: number | null;
  // Last change of one of the caller's own agents (scope=user rows only): an
  // install or import makes that agent the one shown for its name.
  updated_at?: number | null;
  // One of the caller's own agents (scope=user rows only). The picker lists
  // these under Agents whatever their harness: an installed agent on a native
  // CLI is still the user's agent, not a harness row.
  mine?: true;
  // Session id used to fetch the full agent spec on hover. Only set on
  // session-discovered agents (custom uploads); absent on catalog agents
  // whose full data is already present from GET /v1/agents.
  sessionId?: string;
}

const DISPLAY_NAMES: Record<string, string> = {
  // nessie is no longer seeded, but older deployments retain their row.
  nessie: "Nessie",
  polly: "Polly",
  debby: "Debby",
};

/**
 * The vendor whose stock harness row this is: the canonical wrapper name
 * (`claude-native-ui`) or a clone of it. A custom agent that merely runs on a
 * native harness is its own picker entry, labelled by its own name.
 */
function stockNativeAgent(
  agent: Pick<AvailableAgent, "name" | "harness">,
): NativeCodingAgentSpec | undefined {
  const spec = nativeCodingAgentForAvailableAgent(agent);
  return spec !== undefined && agentRootName(agent.name) === spec.agentName ? spec : undefined;
}

/**
 * The vendor wrapper slot a row folds into for dedup and shadow removal: the
 * stock wrapper, or a flagless legacy/session row that matches a native vendor
 * by harness alone. A row the server flags `builtin` keeps its own picker row.
 */
function nativeWrapperSlot(
  agent: Pick<AvailableAgent, "name" | "harness" | "builtin">,
): NativeCodingAgentSpec | undefined {
  const stock = stockNativeAgent(agent);
  if (stock !== undefined) return stock;
  if (agent.builtin !== undefined) return undefined;
  return nativeCodingAgentForAvailableAgent(agent);
}

function displayNameForAgent(name: string, harness?: string | null): string {
  return (
    stockNativeAgent({ name, harness: harness ?? null })?.displayName ??
    DISPLAY_NAMES[name] ??
    capitalizeAgentName(name)
  );
}

/** Keep one row per stock native wrapper, preferring the canonically named one. */
function dedupeNativeAgents(agents: AvailableAgent[]): AvailableAgent[] {
  const result: AvailableAgent[] = [];
  const stockIndex = new Map<string, number>();
  for (const agent of agents) {
    const stock = nativeWrapperSlot(agent);
    if (stock === undefined) {
      result.push(agent);
      continue;
    }
    const existingIndex = stockIndex.get(stock.key);
    if (existingIndex === undefined) {
      stockIndex.set(stock.key, result.length);
      result.push(agent);
      continue;
    }
    const existing = result[existingIndex];
    if (agent.name === stock.agentName && existing.name !== stock.agentName) {
      result[existingIndex] = agent;
    }
  }
  return result;
}

/** Wire row of the built-in list, GET /v1/agents. */
interface BuiltinAgentWire {
  id: string;
  name: string;
  description?: string | null;
  harness?: string | null;
  skills?: SkillSummary[];
  // True only for server-seeded built-ins (deterministic id). Absent on
  // older servers, where every catalog row degrades to a protected entry.
  builtin?: boolean;
  created_at?: number | null;
  updated_at?: number | null;
}

interface BuiltinAgentsListWire {
  data: BuiltinAgentWire[];
  has_more?: boolean;
  last_id?: string | null;
  // Packaged built-ins the deployment trimmed via OMNIGENT_SEEDED_AGENTS.
  // Absent on older servers.
  suppressed_agent_names?: string[];
}

const NO_SUPPRESSED_NAMES: ReadonlySet<string> = new Set();

/** The built-in catalog plus the packaged names the deployment hides. */
export interface AgentCatalog {
  agents: AvailableAgent[];
  // A hidden built-in with prior sessions must not resurface from session
  // discovery as a "custom" agent, so the merge drops these names.
  suppressedNames: ReadonlySet<string>;
}

/**
 * Fetch the built-in agents from the read-only list `GET /v1/agents`
 * (see designs/BUILTIN_AGENTS.md).
 */
export async function fetchAgentCatalog(): Promise<AgentCatalog> {
  const rows: BuiltinAgentWire[] = [];
  const suppressedNames = new Set<string>();
  let after: string | null = null;
  // Each page provides the cursor for the next request.
  /* oxlint-disable no-await-in-loop */
  do {
    const params = new URLSearchParams();
    if (after !== null) params.set("after", after);
    const url = params.size ? `/v1/agents?${params}` : "/v1/agents";
    const res = await authenticatedFetch(url);
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    const body = (await res.json()) as BuiltinAgentsListWire;
    rows.push(...body.data);
    for (const name of body.suppressed_agent_names ?? []) suppressedNames.add(name);
    after = body.has_more === true && body.last_id ? body.last_id : null;
  } while (after != null);
  /* oxlint-enable no-await-in-loop */

  const agents = rows.map(agentFromWire);
  return { agents, suppressedNames };
}

function agentFromWire(a: BuiltinAgentWire): AvailableAgent {
  return {
    id: a.id,
    name: a.name,
    display_name: displayNameForAgent(a.name, a.harness),
    description: a.description ?? null,
    harness: a.harness ?? null,
    skills: a.skills ?? [],
    // Omit rather than set to undefined so toEqual comparisons aren't
    // sensitive to absent-vs-undefined. Logic that reads builtin treats
    // undefined as "protected" (same as true), so omission is safe.
    ...(a.builtin !== undefined ? { builtin: a.builtin } : {}),
    ...(a.created_at !== undefined ? { created_at: a.created_at } : {}),
  };
}

// The caller's own agents are read until this many distinct names, or this many pages.
const USER_AGENT_NAME_CAP = 50;
const USER_AGENT_PAGE_CAP = 5;

/** The caller's own agents, and whether the read stopped before the oldest of them. */
export interface UserAgentList {
  agents: AvailableAgent[];
  truncated: boolean;
}

/**
 * Fetch the caller's own agents, `GET /v1/agents?scope=user` (installed with
 * `omnigent agent add` or uploaded). Follows the cursor until 50 agent names,
 * since a page can come back empty when the server skipped only copies, or
 * repeat one name (servers before shared uploads kept a row per run).
 * Past 5 pages, or 50 names, older agents go unread and the list says so.
 */
export async function fetchUserAgents(): Promise<UserAgentList> {
  const rows: BuiltinAgentWire[] = [];
  const names = new Set<string>();
  let after: string | null = null;
  let truncated = true;
  /* oxlint-disable no-await-in-loop */
  for (let page = 0; page < USER_AGENT_PAGE_CAP && names.size < USER_AGENT_NAME_CAP; page++) {
    const params = new URLSearchParams({ scope: "user", limit: "50" });
    if (after !== null) params.set("after", after);
    const res = await authenticatedFetch(`/v1/agents?${params}`);
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    const body = (await res.json()) as BuiltinAgentsListWire;
    let skipped = false;
    for (const row of body.data) {
      const name = agentRootName(row.name);
      if (names.size >= USER_AGENT_NAME_CAP && !names.has(name)) {
        skipped = true;
        continue;
      }
      names.add(name);
      rows.push(row);
    }
    if (body.has_more !== true) {
      truncated = skipped;
      break;
    }
    if (!body.last_id || body.last_id === after) break;
    after = body.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  return {
    agents: rows.map((a) => ({
      ...agentFromWire(a),
      updated_at: a.updated_at ?? null,
      mine: true as const,
    })),
    truncated,
  };
}

interface DiscoveredSessionAgent {
  agentId: string;
  agentName: string;
  createdAt: number | null;
  agent: AvailableAgent;
}

type MineSessions = ReturnType<typeof useSidebarData>["mine"];

/** The agents of the first 30 owned sessions the sidebar loaded, name-only. */
function discoverSessionAgents(mineData: NonNullable<MineSessions["data"]>): AvailableAgent[] {
  const agents = new Map<string, AvailableAgent>();
  for (const row of mineData.pages.flatMap((page) => page.data).slice(0, 30)) {
    if (!row.agent_id || !row.agent_name || agents.has(row.agent_id)) continue;
    agents.set(row.agent_id, {
      id: row.agent_id,
      name: row.agent_name,
      display_name: displayNameForAgent(row.agent_name),
      description: null,
      harness: null,
      skills: [],
      sessionId: row.id,
      created_at: row.created_at,
    });
  }
  return [...agents.values()];
}

/** Discover agents from the first 30 owned sessions already loaded by the sidebar. */
export function useSessionAgents(enabled = true) {
  const { mine } = useSidebarData();
  const data = useMemo(
    () => (enabled && mine.data ? discoverSessionAgents(mine.data) : undefined),
    [enabled, mine.data],
  );
  // A disabled reader ignores the shared Mine list, including its failures.
  return {
    data,
    error: enabled ? mine.error : null,
    isError: enabled && mine.isError,
    refetch: mine.refetch,
  };
}

/**
 * The harness of the agent a session runs, from `GET /v1/sessions/{id}/agent`.
 * Rejects when the server couldn't read it, so the lookup is retried later.
 */
async function fetchSessionAgentHarness(sessionId: string): Promise<string> {
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sessionId)}/agent`);
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const harness = ((await res.json()) as AgentObjectWire).harness;
  if (!harness) throw new Error("the session's agent has no readable harness");
  return harness;
}

/** Wire shape of `GET /v1/sessions/{id}/agent` (AgentObject). */
interface AgentObjectWire {
  id: string;
  name: string;
  description?: string | null;
  harness?: string | null;
  skills?: SkillSummary[];
}

function sessionAgentFromDiscovery(discovered: DiscoveredSessionAgent): AvailableAgent {
  return discovered.agent;
}

/**
 * Fetch harness, description, and skills for a session-discovered agent and
 * patch them into the ["available-agents"] cache. Call on hover so the data
 * is ready before the user clicks — zero cost for agents they never hover.
 */
export async function prefetchAvailableAgentDetails(
  agent: AvailableAgent,
  queryClient: QueryClient,
): Promise<void> {
  if (!agent.sessionId || agent.harness !== null || agent.description !== null) return;
  try {
    const res = await authenticatedFetch(
      `/v1/sessions/${encodeURIComponent(agent.sessionId)}/agent`,
    );
    if (!res.ok) return;
    const json = (await res.json()) as AgentObjectWire;
    // Prefix match: patches the bare list and every pinned variant alike.
    queryClient.setQueriesData<AvailableAgent[]>({ queryKey: ["available-agents"] }, (prev) => {
      if (!prev) return prev;
      const enriched = prev.map((a) =>
        a.id !== agent.id
          ? a
          : {
              ...a,
              display_name: displayNameForAgent(json.name, json.harness),
              description: json.description ?? null,
              harness: json.harness ?? null,
              skills: json.skills ?? [],
            },
      );
      // If enrichment folds this agent into a stock native wrapper and that
      // wrapper's seeded row already exists, drop it so it isn't a duplicate row.
      const enrichedAgent = enriched.find((a) => a.id === agent.id);
      const enrichedKey = enrichedAgent ? nativeWrapperSlot(enrichedAgent)?.key : undefined;
      if (enrichedKey) {
        const builtinExists = enriched.some(
          (a) => a.id !== agent.id && nativeWrapperSlot(a)?.key === enrichedKey,
        );
        if (builtinExists) return enriched.filter((a) => a.id !== agent.id);
      }
      return enriched;
    });
  } catch {
    // Best-effort — agent stays name-only on failure.
  }
}

const combineLookupResults = (
  results: { data?: AvailableAgent | null; isSuccess: boolean; isError: boolean }[],
) =>
  results.map((result) => ({
    agent: result.data ?? null,
    settled: result.isSuccess || result.isError,
  }));

const agentByIdQueryKey = (id: string) => ["available-agent-by-id", id] as const;

/**
 * One agent by id, `GET /v1/agents/{id}`; `null` when the route doesn't return it.
 * That route omits legacy and other owners' agents that a session can still run,
 * so `null` says the agent isn't listed, not that it doesn't exist.
 */
async function fetchAgentById(id: string): Promise<AvailableAgent | null> {
  const res = await authenticatedFetch(`/v1/agents/${encodeURIComponent(id)}`);
  if (res.status === 404 || res.status === 403) return null;
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const body = (await res.json()) as BuiltinAgentWire & { user_owned?: boolean };
  return {
    ...agentFromWire(body),
    updated_at: body.updated_at ?? null,
    ...(body.user_owned === true ? { mine: true as const } : {}),
  };
}

/**
 * Add the agents looked up by id to a list, replacing a session-derived row of the
 * same id, which carries no harness, description, skills or ownership.
 */
function withLookedUpAgents(agents: AvailableAgent[], lookedUp: AvailableAgent[]) {
  if (lookedUp.length === 0) return agents;
  const rows = [...agents];
  for (const agent of lookedUp) {
    const index = rows.findIndex((row) => row.id === agent.id);
    if (index < 0) rows.push(agent);
    else if (rows[index]!.sessionId !== undefined) rows[index] = agent;
  }
  return rows;
}

/**
 * Append the pinned agents that name deduplication dropped, so a configured agent
 * stays selectable. A pin must not resurface a trimmed built-in from session
 * history; the caller's own same-named agent still resolves through `userAgents`.
 */
function restorePinnedAgents(
  merged: AvailableAgent[],
  pinnedAgentIds: string[],
  sources: {
    catalog: AgentCatalog;
    userAgents: AvailableAgent[];
    sessionAgents: AvailableAgent[];
  },
): AvailableAgent[] {
  const { catalog, userAgents, sessionAgents } = sources;
  for (const id of pinnedAgentIds) {
    if (merged.some((agent) => agent.id === id)) continue;
    const sessionAgent = sessionAgents.find((a) => a.id === id);
    const agent =
      (sessionAgent && !catalog.suppressedNames.has(agentRootName(sessionAgent.name))
        ? sessionAgent
        : undefined) ??
      catalog.agents.find((a) => a.id === id) ??
      userAgents.find((a) => a.id === id);
    if (agent) merged.push(agent);
  }
  return merged;
}

/** Keep configured agent ids through name deduplication within the available sources. */
async function fetchAvailableAgents(
  pinnedAgentIds: string[],
  queryClient: QueryClient,
  sessionAgents: AvailableAgent[],
  includeUserAgents = false,
): Promise<AvailableAgent[]> {
  // In parallel, so the caller's agents add no latency to the picker.
  const [catalog, userAgents] = await Promise.all([
    queryClient.fetchQuery({
      queryKey: AGENT_CATALOG_QUERY_KEY,
      queryFn: fetchAgentCatalog,
      staleTime: AVAILABLE_AGENTS_STALE_MS,
    }),
    includeUserAgents
      ? queryClient
          .fetchQuery({
            queryKey: USER_AGENTS_QUERY_KEY,
            queryFn: fetchUserAgents,
            staleTime: AVAILABLE_AGENTS_STALE_MS,
          })
          .then((list) => list.agents)
          .catch(() => [] as AvailableAgent[])
      : Promise.resolve([] as AvailableAgent[]),
  ]);
  const discovered = sessionAgents.map((agent) => ({
    agentId: agent.id,
    agentName: agent.name,
    createdAt: agent.created_at ?? null,
    agent,
  }));
  const merged = mergeAvailableAgents(
    catalog.agents,
    discovered,
    userAgents,
    catalog.suppressedNames,
  );
  return restorePinnedAgents(merged, pinnedAgentIds, {
    catalog,
    userAgents,
    sessionAgents,
  });
}

function mergeAvailableAgents(
  catalog: AvailableAgent[],
  discovered: DiscoveredSessionAgent[],
  userAgents: AvailableAgent[] = [],
  suppressedNames: ReadonlySet<string> = new Set(),
): AvailableAgent[] {
  // Seeded built-ins are emitted verbatim and protected; user-registered
  // templates seed the newest-wins buckets so an upload can supersede them.
  // `builtin !== false` keeps both true (seeded) and undefined (older server,
  // no flag) protected — only an explicit false marks a supersedable
  // user-registered template.
  const seeded = dedupeNativeAgents(catalog.filter((a) => a.builtin !== false));
  const userTemplates = catalog.filter((a) => a.builtin === false);
  const catalogIds = new Set(catalog.map((a) => a.id));
  const userAgentIds = new Set(userAgents.map((a) => a.id));
  const seededNames = new Set(seeded.map((a) => agentRootName(a.name)));
  const hasKiroBuiltin = seeded.some((a) => nativeWrapperSlot(a)?.key === "kiro");
  const kiroLegacyNames = new Set(["kiro"]);

  const recencyOf = (a: AvailableAgent): number => a.created_at ?? 0;

  // Choose the newest catalog candidate for each base name.
  interface Candidate {
    recency: number;
    template: AvailableAgent | null;
    discovered: DiscoveredSessionAgent | null;
  }
  const byName = new Map<string, Candidate>();

  // Seed with user-registered templates. A template name is globally unique
  // among catalog rows, so it cannot collide with a seeded built-in; guard
  // defensively anyway. Rooting seeded names also drops stale fork rows from
  // older catalogs once their canonical built-in is present.
  for (const t of userTemplates) {
    const base = agentRootName(t.name);
    if (seededNames.has(base)) continue;
    byName.set(base, { recency: recencyOf(t), template: t, discovered: null });
  }

  for (const agent of discovered) {
    // Peel EVERY clone layer: a fork of a fork is named
    // `"<name> (fork ag_a) (fork ag_b)"`, and a single-layer strip would
    // leave a non-matching name that slips the seeded-shadow check.
    const base = agentRootName(agent.agentName);
    // Bound a catalog agent directly (seeded built-in OR user template):
    // already represented (verbatim, or as a candidate above).
    if (catalogIds.has(agent.agentId)) continue;
    // One of the caller's own agents: ranked below by its own changes, not by
    // when a session using it started.
    if (userAgentIds.has(agent.agentId)) continue;
    // Seeded built-in name (incl. fork/switch clones): the built-in wins.
    if (seededNames.has(base)) continue;
    // A packaged built-in the deployment trimmed: hidden, not a custom upload.
    if (suppressedNames.has(base)) continue;
    if (hasKiroBuiltin && kiroLegacyNames.has(base.toLocaleLowerCase())) continue;
    // Genuine custom upload (or a clone of one). Newest same-named row wins,
    // superseding an older user-registered template seeded above. Strict `>`
    // so equal recency keeps the FIRST seen — the discovery is newest-first, so
    // ties preserve the catalog ordering.
    const recency = agent.createdAt ?? 0;
    const existing = byName.get(base);
    if (!existing || recency > existing.recency) {
      byName.set(base, { recency, template: null, discovered: agent });
    }
  }

  // The caller's own agents come by id from the server, and the one changed
  // last represents its name, so a fresh install or import is the one shown.
  for (const agent of userAgents) {
    const base = agentRootName(agent.name);
    if (seededNames.has(base)) continue;
    const recency = Math.max(agent.updated_at ?? 0, agent.created_at ?? 0);
    const existing = byName.get(base);
    if (!existing || recency >= existing.recency) {
      byName.set(base, { recency, template: agent, discovered: null });
    }
  }

  const resolved = Array.from(byName.values())
    .map((c) => (c.template !== null ? c.template : sessionAgentFromDiscovery(c.discovered!)))
    .filter((agent) => nativeWrapperSlot(agent)?.key !== "kiro" || !hasKiroBuiltin);
  // Seeded built-ins first; user templates / custom uploads follow, newest
  // first. NewChatDialog's display-order sort is stable, so unranked names
  // keep this relative order.
  resolved.sort((a, b) => recencyOf(b) - recencyOf(a));
  return [...seeded, ...resolved];
}

// Catalog-only list backing the placeholder rows. Shared by the hook's
// catalog query and the merged queryFn (via fetchQuery), so a picker mount
// issues a single GET /v1/agents for both.
const AGENT_CATALOG_QUERY_KEY = ["available-agents-catalog"] as const;
// The caller's own agents (GET /v1/agents?scope=user); refetch after an install.
export const USER_AGENTS_QUERY_KEY = ["available-agents-user"] as const;
const AVAILABLE_AGENTS_STALE_MS = 30_000;

/**
 * The picker's agents without session discovery: the catalog plus the caller's
 * own agents, flagged and labelled the way the picker shows them.
 *
 * Shares the picker's query keys, and works outside a ``SidebarDataProvider``.
 * Agents known only from a session (a one-off upload) are absent from *data*.
 *
 * @param enabled - Whether to fetch; defaults true.
 * @param options.sessionAgents - Also resolve those session-only agents, with
 *   their harness, from the sidebar's recent sessions, as New Chat offers them.
 * @returns The merged agents (``undefined`` until the catalog loads), whether
 *   the catalog is still loading or failed to load, and a retry.
 */
export function useAgentCatalog(
  enabled = true,
  { sessionAgents: includeSessionAgents = false }: { sessionAgents?: boolean } = {},
): {
  data: AvailableAgent[] | undefined;
  /** All catalog, own and session candidates a pin can restore, with harnesses resolved. */
  harnessAgents: AvailableAgent[];
  /** Built-in names the deployment hides; empty until the catalog loads. */
  suppressedNames: ReadonlySet<string>;
  /**
   * Whether every candidate source loaded without truncation or a failed
   * latest fetch; with ``sessionAgents``, also every session-only harness.
   */
  complete: boolean;
  isLoading: boolean;
  isError: boolean;
  retry: () => void;
} {
  const serverInfo = useServerInfo();
  const includeUserAgents = serverInfo !== "loading" && serverInfo.agent_install === true;
  const catalogQuery = useQuery({
    queryKey: AGENT_CATALOG_QUERY_KEY,
    queryFn: fetchAgentCatalog,
    enabled,
    staleTime: AVAILABLE_AGENTS_STALE_MS,
  });
  const userAgentsQuery = useQuery({
    queryKey: USER_AGENTS_QUERY_KEY,
    queryFn: fetchUserAgents,
    enabled: enabled && includeUserAgents,
    staleTime: AVAILABLE_AGENTS_STALE_MS,
  });
  const acpHarnessIds = useAcpHarnessIds(enabled);
  const harnessLabels = useHarnessLabels(enabled);
  const catalog = catalogQuery.data;
  const userAgentList = userAgentsQuery.data;
  const userAgents = userAgentList?.agents;
  const data = useMemo(
    () =>
      catalog === undefined
        ? undefined
        : applyAcpHarnessCatalog(
            mergeAvailableAgents(catalog.agents, [], userAgents ?? [], catalog.suppressedNames),
            acpHarnessIds,
            harnessLabels,
          ),
    [catalog, userAgents, acpHarnessIds, harnessLabels],
  );
  const mine = useOptionalMineSessions();
  const mineData = includeSessionAgents ? mine?.data : undefined;
  // New Chat also offers these, found only in a recent session, without a harness.
  // Only a deployment that hides a built-in needs them: nothing else is curated.
  const hidesBuiltins = NATIVE_CODING_AGENTS.some((spec) =>
    catalog?.suppressedNames.has(spec.agentName),
  );
  const sessionOnly = useMemo(() => {
    if (catalog === undefined || mineData === undefined || !hidesBuiltins) return [];
    const knownIds = new Set([...catalog.agents, ...(userAgents ?? [])].map((agent) => agent.id));
    // Pins can restore older same-named agents, so keep candidates by id here.
    return discoverSessionAgents(mineData).filter(
      (agent) => !knownIds.has(agent.id) && !catalog.suppressedNames.has(agentRootName(agent.name)),
    );
  }, [catalog, mineData, userAgents, hidesBuiltins]);
  const sessionHarnesses = useQueries({
    queries: sessionOnly.map((agent) => ({
      // By agent, which keeps its harness whichever recent session represents it.
      queryKey: ["session-agent-harness", agent.id],
      queryFn: () => fetchSessionAgentHarness(agent.sessionId!),
      enabled,
      staleTime: 0,
    })),
    combine: (results) => ({
      harnesses: results.map((result) => result.data ?? null),
      resolved: results.every((result) => result.isSuccess),
    }),
  });
  const harnessAgents = useMemo(
    () => [
      ...(catalog?.agents ?? []),
      ...(userAgents ?? []),
      ...sessionOnly.map((agent, index) => ({
        ...agent,
        harness: sessionHarnesses.harnesses[index] ?? null,
      })),
    ],
    [catalog, userAgents, sessionOnly, sessionHarnesses.harnesses],
  );
  const sessionAgentsComplete =
    !includeSessionAgents ||
    (catalog !== undefined && !hidesBuiltins) ||
    (mineData !== undefined && mine?.isError !== true && sessionHarnesses.resolved);
  const { refetch } = catalogQuery;
  const retry = useCallback(() => void refetch(), [refetch]);
  // A failed refetch keeps the last data, so the error flags count too.
  // Past the read cap, an older agent a recent session still offers may be missing.
  const userAgentsComplete =
    serverInfo !== "loading" &&
    (!includeUserAgents ||
      (userAgentList !== undefined && !userAgentsQuery.isError && !userAgentList.truncated));
  return {
    data,
    harnessAgents,
    suppressedNames: catalog?.suppressedNames ?? NO_SUPPRESSED_NAMES,
    complete:
      data !== undefined && !catalogQuery.isError && userAgentsComplete && sessionAgentsComplete,
    isLoading: catalogQuery.isLoading,
    isError: catalogQuery.isError,
    retry,
  };
}

export type PinnedAgentStatus = "found" | "absent" | "pending";

interface UseAvailableAgentsOptions {
  enabled?: boolean;
  /**
   * Preserve configured agent ids even when another agent wins the same-name merge.
   */
  pinnedAgentIds?: string[];
}

/**
 * Stamp the server's generic-ACP identity onto fetched agents.
 *
 * The fetchers above can't read the harness catalog (it's a hook), so the ACP
 * flag and the vendor label are applied here instead. The label matters: a
 * seeded ACP agent's ``name`` is a slug, so the capitalization fallback renders
 * Grok Build as "Grok" and a user's "My Devin Agent" as "My-devin-agent". The
 * catalog carries the real label for both — the vendor's for a builtin row, the
 * user's own for a configured ``acp:<slug>`` agent.
 *
 * Returns the input array untouched when the catalog hasn't loaded, so a
 * consumer's ``useMemo`` doesn't churn on an equivalent copy.
 */
function applyAcpHarnessCatalog(
  agents: AvailableAgent[],
  acpHarnessIds: ReadonlySet<string>,
  harnessLabels: Record<string, string>,
): AvailableAgent[] {
  if (acpHarnessIds.size === 0) return agents;
  return agents.map((agent) => {
    const harness = agent.harness;
    if (harness == null || !acpHarnessIds.has(harness)) return agent;
    return {
      ...agent,
      acpHarness: true,
      // The user's own agent keeps its own name rather than the vendor's.
      display_name: agent.mine
        ? agent.display_name
        : (harnessLabels[harness] ?? agent.display_name),
    };
  });
}

/**
 * New Chat's session-discovered agents from the sidebar's Mine list.
 *
 * @returns ``undefined`` while that list loads, and ``[]`` when it failed or no
 *   sidebar is mounted.
 */
export function useOptionalSessionAgents(): AvailableAgent[] | undefined {
  const mine = useOptionalMineSessions();
  const mounted = mine !== undefined;
  const data = mine?.data;
  const failed = mine?.isError === true;
  return useMemo(() => {
    if (data) return discoverSessionAgents(data);
    return !mounted || failed ? [] : undefined;
  }, [mounted, data, failed]);
}

/**
 * The agents New Chat offers, merged from the same sources as {@link useAvailableAgents}.
 *
 * @param queryClient - The app's query client.
 * @param includeUserAgents - Whether the server offers the caller's own agents.
 * @param harnessCatalog - The loaded harness catalog, for ACP flags and labels.
 * @param sessionAgents - The agents discovered from recent sessions.
 * @returns The merged agents, labelled as the picker shows them.
 */
export async function fetchPickerAgents(
  queryClient: QueryClient,
  includeUserAgents: boolean,
  harnessCatalog: HarnessCatalog,
  sessionAgents: AvailableAgent[],
): Promise<AvailableAgent[]> {
  return applyAcpHarnessCatalog(
    await fetchAvailableAgents([], queryClient, sessionAgents, includeUserAgents),
    harnessCatalog.acpHarnesses,
    harnessCatalog.labels,
  );
}

export function useAvailableAgents(options: UseAvailableAgentsOptions = {}) {
  const enabled = options.enabled ?? true;
  const sessionAgents = useSessionAgents(enabled);
  const serverInfo = useServerInfo();
  const includeUserAgents = serverInfo !== "loading" && serverInfo.agent_install === true;
  // Normalized, order-stable pin key so equivalent pin sets share one cache
  // entry and a caller's fresh array literal doesn't churn the query. Agent
  // ids never contain "," so the join is unambiguous.
  const pinnedIds = options.pinnedAgentIds;
  const pinnedKey = useMemo(
    () =>
      Array.from(new Set(pinnedIds ?? []))
        .sort()
        .join(","),
    [pinnedIds],
  );
  // Read the catalog under the same gate: a disabled picker must not provoke a
  // request. Both values are cached references, so the memoized select keeps a
  // stable identity and TanStack doesn't hand consumers a fresh array per render.
  const acpHarnessIds = useAcpHarnessIds(enabled);
  const harnessLabels = useHarnessLabels(enabled);
  const queryClient = useQueryClient();
  // The harness/built-in rows come entirely from GET /v1/agents, so they must
  // not wait for a slow Mine session load (managed deployments with
  // large session tables). This catalog query resolves fast and feeds the
  // merged query's placeholder below; same enabled gate as the merged query.
  const catalogQuery = useQuery({
    queryKey: AGENT_CATALOG_QUERY_KEY,
    queryFn: () => fetchAgentCatalog(),
    enabled,
    staleTime: AVAILABLE_AGENTS_STALE_MS,
  });
  const { data: catalog } = catalogQuery;
  // The caller's own agents also load without the session list, so a slow or
  // failing list hides neither them nor a stored agent they include.
  const userAgentsQuery = useQuery({
    queryKey: USER_AGENTS_QUERY_KEY,
    queryFn: fetchUserAgents,
    enabled: enabled && includeUserAgents,
    staleTime: AVAILABLE_AGENTS_STALE_MS,
  });
  const userAgents = userAgentsQuery.data?.agents;
  const userAgentsSettled =
    serverInfo !== "loading" &&
    (!includeUserAgents || userAgentsQuery.isSuccess || userAgentsQuery.isError);
  const lookupPinnedAgents = serverInfo !== "loading" && serverInfo.agent_detail === true;
  // Stored ids the catalog and the caller's agents don't list. The detail route returns
  // only operator-authored and the caller's own agents, so a miss still waits for the
  // session list, which can show agents that route won't.
  const unlistedPinnedIds = useMemo(() => {
    if (catalog === undefined || !userAgentsSettled || pinnedKey === "") return [];
    return pinnedKey
      .split(",")
      .filter(
        (id) =>
          !catalog.agents.some((a) => a.id === id) && !(userAgents ?? []).some((a) => a.id === id),
      );
  }, [catalog, userAgents, userAgentsSettled, pinnedKey]);
  // One query per id, so a failed lookup leaves only that id unresolved.
  const pinnedLookups = useQueries({
    queries: unlistedPinnedIds.map((id) => ({
      queryKey: agentByIdQueryKey(id),
      queryFn: () => fetchAgentById(id),
      enabled: enabled && lookupPinnedAgents,
      staleTime: AVAILABLE_AGENTS_STALE_MS,
    })),
    combine: combineLookupResults,
  });
  const pinnedLookupAgents = useMemo(
    () =>
      pinnedLookups.flatMap(({ agent }) =>
        agent !== null &&
        (agent.mine === true || !(catalog?.suppressedNames.has(agentRootName(agent.name)) ?? false))
          ? [agent]
          : [],
      ),
    [pinnedLookups, catalog],
  );
  // Resolved only once every stored id was found: an id the detail route doesn't
  // return may still be a session's agent, so it waits for the session list.
  const pinnedAgentsResolved =
    catalog !== undefined &&
    userAgentsSettled &&
    (unlistedPinnedIds.length === 0 ||
      (lookupPinnedAgents &&
        unlistedPinnedIds.every((id) => pinnedLookupAgents.some((agent) => agent.id === id))));
  // Looked-up agents join whichever list is showing, so a lookup that recovers later
  // reaches consumers without waiting for the cached merged list to refetch.
  const select = useMemo(
    () => (agents: AvailableAgent[]) =>
      applyAcpHarnessCatalog(
        withLookedUpAgents(agents, pinnedLookupAgents),
        acpHarnessIds,
        harnessLabels,
      ),
    [pinnedLookupAgents, acpHarnessIds, harnessLabels],
  );
  // Render catalog, owned, and resolved pinned agents while session discovery loads.
  // Consumers check `pinnedAgentsResolved` before judging stored ids.
  const placeholderData = useMemo(() => {
    if (catalog === undefined) return undefined;
    const rows = mergeAvailableAgents(
      catalog.agents,
      [],
      userAgents ?? [],
      catalog.suppressedNames,
    );
    // The observer keeps a placeholder's selected value while this reference holds,
    // so a lookup that lands later has to change it, not only `select`.
    return withLookedUpAgents(
      restorePinnedAgents(rows, pinnedKey === "" ? [] : pinnedKey.split(","), {
        catalog,
        userAgents: userAgents ?? [],
        sessionAgents: [],
      }),
      pinnedLookupAgents,
    );
  }, [catalog, userAgents, pinnedLookupAgents, pinnedKey]);
  const query = useQuery({
    // Recompute when the first 30 Mine sessions change; hover patches match the prefix.
    queryKey: ["available-agents", pinnedKey, sessionAgents.data ?? null, includeUserAgents],
    // fetchQuery dedupes with the catalog query's in-flight fetch, so the
    // merged fetch reuses (not repeats) the catalog request.
    queryFn: () =>
      fetchAvailableAgents(
        pinnedKey === "" ? [] : pinnedKey.split(","),
        queryClient,
        sessionAgents.data ?? [],
        includeUserAgents,
      ),
    enabled: enabled && (sessionAgents.data !== undefined || sessionAgents.isError),
    staleTime: AVAILABLE_AGENTS_STALE_MS,
    placeholderData,
    select,
  });
  // A lookup still on its way, whatever the session list has done: an absent stored
  // agent may be about to resolve, so a consumer must not pick another one yet.
  // A finished list that already holds the agent makes its lookup moot.
  const finishedList = query.isPlaceholderData ? undefined : query.data;
  const pinnedLookupPending =
    pinnedKey !== "" &&
    !pinnedAgentsResolved &&
    ((catalog === undefined && !catalogQuery.isError) ||
      !userAgentsSettled ||
      (lookupPinnedAgents &&
        pinnedLookups.some(
          ({ settled }, index) =>
            !settled && !finishedList?.some((agent) => agent.id === unlistedPinnedIds[index]),
        )));
  // Per stored id: `found`, `absent` (the finished list and the by-id lookup both
  // lack it, so nothing else will supply it) or `pending`. A miss by id alone is not
  // proof of absence, so it waits for the list.
  const pinnedAgentStatus: Record<string, PinnedAgentStatus> = {};
  for (const id of pinnedKey === "" ? [] : pinnedKey.split(",")) {
    const lookupIndex = unlistedPinnedIds.indexOf(id);
    const found =
      catalog?.agents.some((a) => a.id === id) ||
      (userAgents ?? []).some((a) => a.id === id) ||
      pinnedLookupAgents.some((a) => a.id === id) ||
      finishedList?.some((a) => a.id === id);
    const lookupDone =
      !lookupPinnedAgents || (lookupIndex >= 0 && pinnedLookups[lookupIndex]?.settled === true);
    pinnedAgentStatus[id] = found
      ? "found"
      : finishedList !== undefined && lookupDone
        ? "absent"
        : "pending";
  }
  return {
    ...query,
    isLoading: query.isLoading || (enabled && query.isPending && catalogQuery.isPending),
    /** Whether every stored id missing from a placeholder list was found by id, so it can be judged. */
    pinnedAgentsResolved,
    /** A stored-agent lookup is still running, even after the session list settled. */
    pinnedLookupPending,
    /** Where each stored id stands; see {@link PinnedAgentStatus}. */
    pinnedAgentStatus,
  };
}
