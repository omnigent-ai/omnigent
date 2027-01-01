import { useQuery } from "@tanstack/react-query";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import { authenticatedFetch } from "@/lib/identity";

/**
 * Shared display-name helpers for agents and brain harnesses, used by
 * both composers (the new-chat landing picker and the in-session chat
 * picker) so the two surfaces can't drift on capitalization or wording.
 */

/**
 * Brain harnesses offered as a per-session override on bundle agents
 * (executor.type: omnigent — polly, debby, and other YAML agents). Keys
 * are canonical server harness ids, values are picker labels. Native
 * terminal wrappers (claude-native / codex-native) are deliberately
 * absent: an agent whose declared harness isn't in this map gets no
 * harness options or pill suffix at all. ``openai-agents`` is likewise
 * omitted — it stays a valid harness for YAML specs (the server
 * ``harness_labels`` catalog drops it too), but is not offered as a pick.
 */
export const BRAIN_HARNESS_LABELS: Record<string, string> = {
  // Insertion order IS the fly-out's menu order.
  "claude-sdk": "Claude SDK",
  codex: "Codex",
  cursor: "Cursor",
  pi: "Pi",
  antigravity: "Antigravity",
  copilot: "Copilot",
};

/** One raw setup step from the server's ``/v1/harnesses`` catalog. */
export interface SetupStepWire {
  kind: string;
  title: string;
  detail: string;
  action: string;
  command: string | null;
  status_key: string | null;
}

interface HarnessCatalogRow {
  id?: string;
  label?: string;
  // Declared capability profile: ``integration_mode`` recognizes the
  // generic-ACP family, ``effort`` names the reasoning-effort ladder, and
  // ``workspace_file_mentions`` marks agents that open "@"-mentioned paths, and
  // ``workspace_trust_preanswered`` marks harnesses whose workspace trust
  // Omnigent answers at launch, so none of them needs ids hardcoded here.
  capabilities?: {
    integration_mode?: string | null;
    effort?: string | null;
    workspace_file_mentions?: boolean | null;
    workspace_trust_preanswered?: boolean | null;
    parent_answerable_questions?: boolean | null;
    usage_reporting?: boolean | null;
  } | null;
}

/** ``capabilities.integration_mode`` of every generic-ACP harness. */
const ACP_INTEGRATION_MODE = "acp-subprocess";

interface HarnessCatalogWire {
  data?: HarnessCatalogRow[];
  usage_harnesses?: string[];
  idle_usage_providers?: Record<string, string>;
  // Setup steps keyed by EVERY harness spelling a session may declare (native
  // wrappers + installable non-picker ids), not just the picker rows in `data`.
  setup_steps?: Record<string, SetupStepWire[]>;
  // Each native harness's default Factory role mode, keyed by spelling like setup_steps.
  factory_role_modes?: Record<string, string>;
}

export interface HarnessCatalog {
  /** harness id → picker label, merged over the built-in defaults. */
  labels: Record<string, string>;
  /** harness spelling → ordered setup steps (install/auth) the server describes. */
  setupSteps: Record<string, SetupStepWire[]>;
  /** ids the server declares generic-ACP — see {@link useAcpHarnessIds}. */
  acpHarnesses: ReadonlySet<string>;
  /** harness id → declared effort family (``anthropic``, ``openai``, …). */
  effortFamilies: Record<string, string>;
  /** ids the server declares ``workspace_file_mentions`` for. */
  fileMentionHarnesses: ReadonlySet<string>;
  /** ids the server declares ``workspace_trust_preanswered`` for. */
  workspaceTrustPreAnsweredHarnesses: ReadonlySet<string>;
  /** native harness → its default Factory role mode, e.g. ``pi-native`` → ``ask``. */
  factoryRoleModes: Readonly<Record<string, string>>;
  /** Null on older servers with no usage declarations. */
  usageHarnesses: ReadonlySet<string> | null;
  idleUsageProviders: Record<string, string>;
}

/** Pull each row's declared effort family; rows without one are skipped. */
export function effortFamiliesFromCatalog(
  rows: readonly HarnessCatalogRow[],
): Record<string, string> {
  const families: Record<string, string> = {};
  for (const row of rows) {
    const family = row.capabilities?.effort;
    if (typeof row.id === "string" && typeof family === "string") families[row.id] = family;
  }
  return families;
}

export async function fetchHarnessCatalog(): Promise<HarnessCatalog> {
  const res = await authenticatedFetch("/v1/harnesses");
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const body = (await res.json()) as HarnessCatalogWire;
  const labels: Record<string, string> = { ...BRAIN_HARNESS_LABELS };
  const acpHarnesses = new Set<string>();
  const fileMentionHarnesses = new Set<string>();
  const workspaceTrustPreAnsweredHarnesses = new Set<string>();
  const usageHarnesses = new Set(Array.isArray(body.usage_harnesses) ? body.usage_harnesses : []);
  for (const row of body.data ?? []) {
    if (typeof row.id !== "string") continue;
    if (typeof row.label === "string") labels[row.id] = row.label;
    if (row.capabilities?.integration_mode === ACP_INTEGRATION_MODE) acpHarnesses.add(row.id);
    if (row.capabilities?.workspace_file_mentions === true) fileMentionHarnesses.add(row.id);
    if (row.capabilities?.workspace_trust_preanswered === true)
      workspaceTrustPreAnsweredHarnesses.add(row.id);
    if (row.capabilities?.usage_reporting === true) usageHarnesses.add(row.id);
  }
  // The server keys setup_steps by every spelling (codex-native, opencode, …)
  // so the dialog resolves whatever harness the session declares.
  const setupSteps =
    body.setup_steps && typeof body.setup_steps === "object" ? body.setup_steps : {};
  const factoryRoleModes: Record<string, string> = {};
  const roleModesWire = body.factory_role_modes;
  if (roleModesWire && typeof roleModesWire === "object" && !Array.isArray(roleModesWire)) {
    for (const [harness, mode] of Object.entries(roleModesWire)) {
      if (typeof mode === "string") factoryRoleModes[harness] = mode;
    }
  }
  return {
    labels,
    setupSteps,
    acpHarnesses,
    effortFamilies: effortFamiliesFromCatalog(body.data ?? []),
    fileMentionHarnesses,
    workspaceTrustPreAnsweredHarnesses,
    factoryRoleModes,
    idleUsageProviders: body.idle_usage_providers ?? {},
    usageHarnesses:
      Array.isArray(body.usage_harnesses) || usageHarnesses.size ? usageHarnesses : null,
  };
}

// Every hook below shares one request + cache entry, each selecting its own
// slice. ``enabled`` lets a caller that is itself disabled avoid provoking the
// request (the agent picker keeps its catalog read in step with its own fetch).
function useHarnessCatalogQuery<T>(select: (c: HarnessCatalog) => T, enabled: boolean) {
  return useQuery({
    queryKey: ["harness-labels"],
    queryFn: fetchHarnessCatalog,
    staleTime: 30_000,
    enabled,
    select,
  });
}

function useHarnessCatalog<T>(select: (c: HarnessCatalog) => T, fallback: T, enabled = true): T {
  return useHarnessCatalogQuery(select, enabled).data ?? fallback;
}

/**
 * Sentinel value sent as ``harness_override`` when the user picks "auto".
 * The server resolves it to a real harness + model via the intelligent router
 * and never persists this string literal.
 */
export const AUTO_HARNESS_ID = "auto";

/**
 * Picker sentinel for Smart Routing as a top-level harness — the landing
 * dropdown's "Harnesses" row, with no bundle agent behind it. Client-side only:
 * the create request sends {@link AUTO_HARNESS_ID} as ``harness_override`` with
 * a native wrapper ``agent_id`` as a placeholder, and the server rebinds the
 * session to whichever native wrapper (Claude Code / Codex) the router picks
 * from the first message. Kept distinct from {@link AUTO_HARNESS_ID} so the
 * bundle-agent auto path (a brain-harness override on Polly / Debby) and this
 * one can't be confused in picker state.
 */
export const AUTO_NATIVE_HARNESS_ID = "auto-native";

/**
 * User-facing name for smart routing, covering both the per-harness Model
 * option (the ``__smart__`` sentinel, router picks the model per turn) and the
 * fully-auto harness ({@link AUTO_HARNESS_ID}, router picks harness AND model).
 */
export const SMART_ROUTING_LABEL = "Smart Routing";

/**
 * Whether a harness id is one of the fully-auto sentinels, i.e. the router owns
 * the harness pick. Use the individual ids where the two flavors differ.
 *
 * @param harness - Harness id from picker state, or null/undefined when unset.
 * @returns True for {@link AUTO_HARNESS_ID} or {@link AUTO_NATIVE_HARNESS_ID}.
 */
export function isAutoHarness(harness: string | null | undefined): boolean {
  return harness === AUTO_HARNESS_ID || harness === AUTO_NATIVE_HARNESS_ID;
}

/** One-line behavior blurb for {@link SMART_ROUTING_LABEL}, shown next to the
 *  config modal's Agent Harness row and as the composer chip's hover text. */
export const AUTO_HARNESS_DESCRIPTION = "Harness and model picked per task by smart routing";

export function useBrainHarnessLabels(smartRoutingEnabled = false): Record<string, string> {
  const base = useHarnessCatalog((c) => c.labels, BRAIN_HARNESS_LABELS);
  if (!smartRoutingEnabled) return base;
  // Prepend the "auto" sentinel so it appears first in the picker.
  return { [AUTO_HARNESS_ID]: SMART_ROUTING_LABEL, ...base };
}

const NO_SETUP_STEPS: Record<string, SetupStepWire[]> = {};

/** harness id → the server's ordered setup steps (for the setup dialog). */
export function useHarnessSetupSteps(): Record<string, SetupStepWire[]> {
  return useHarnessCatalog((c) => c.setupSteps, NO_SETUP_STEPS);
}

/** harness id → picker label, exactly as the server names it. */
export function useHarnessLabels(enabled = true): Record<string, string> {
  return useHarnessCatalog((c) => c.labels, BRAIN_HARNESS_LABELS, enabled);
}

const NO_ACP_HARNESSES: ReadonlySet<string> = new Set<string>();

/**
 * Harness ids the server declares generic-ACP (``integration_mode ===
 * "acp-subprocess"``) — builtin ACP CLI rows (``devin``, ``grok``) and
 * user-configured ``acp:<slug>`` agents alike.
 *
 * Server-derived on purpose: a new builtin ACP row is one data entry in
 * ``omnigent/acp_cli_harnesses.py``, and the picker recognizes it (grouping +
 * label) with no frontend change. Empty until the catalog loads, and on a
 * server too old to report capabilities — callers fall back to the id
 * heuristic in ``agentGrouping``.
 */
export function useAcpHarnessIds(enabled = true): ReadonlySet<string> {
  return useHarnessCatalog((c) => c.acpHarnesses, NO_ACP_HARNESSES, enabled);
}

const NO_FILE_MENTION_HARNESSES: ReadonlySet<string> = new Set<string>();
const NO_WORKSPACE_TRUST_PRE_ANSWERED_HARNESSES: ReadonlySet<string> = new Set<string>();

/**
 * Catalog harness ids whose agent opens an "@"-mentioned workspace path
 * (``capabilities.workspace_file_mentions``). Native wrappers aren't catalog
 * rows; ``harnessSupportsFileMentions`` covers them via the native registry.
 */
export function useFileMentionHarnesses(enabled = true): ReadonlySet<string> {
  return useHarnessCatalog((c) => c.fileMentionHarnesses, NO_FILE_MENTION_HARNESSES, enabled);
}

/**
 * Catalog harness ids whose workspace trust Omnigent answers at launch
 * (``capabilities.workspace_trust_preanswered``). Shares the ``["harness-labels"]``
 * request with every other catalog hook, so reading it costs no extra fetch.
 */
export function useWorkspaceTrustPreAnsweredHarnesses(enabled = true): ReadonlySet<string> {
  return useHarnessCatalog(
    (c) => c.workspaceTrustPreAnsweredHarnesses,
    NO_WORKSPACE_TRUST_PRE_ANSWERED_HARNESSES,
    enabled,
  );
}

const NO_FACTORY_ROLE_MODES: Readonly<Record<string, string>> = {};

/**
 * Native harness → the default mode its Factory roles launch in, as the server
 * declares it; `undefined` while the catalog loads. Empty on a server that
 * declares none, when the read fails, and when `enabled` is false.
 */
export function useFactoryRoleModes(enabled = true): Readonly<Record<string, string>> | undefined {
  const { data, isError } = useHarnessCatalogQuery((c) => c.factoryRoleModes, enabled);
  if (data !== undefined) return data;
  return enabled && !isError ? undefined : NO_FACTORY_ROLE_MODES;
}

const NO_EFFORT_FAMILIES: Record<string, string> = {};

export function useIdleUsageProviders(): Record<string, string> {
  return useHarnessCatalog((catalog) => catalog.idleUsageProviders, {}, false);
}

/** Includes native session ids that are absent from the picker. */
export function useUsageHarnesses(enabled: boolean): ReadonlySet<string> | null {
  return useHarnessCatalog((catalog) => catalog.usageHarnesses, null, enabled);
}

/** harness id → declared effort family, from ``/v1/harnesses`` ``capabilities.effort``. */
export function useHarnessEffortFamilies(enabled = true): Record<string, string> {
  return useHarnessCatalog((c) => c.effortFamilies, NO_EFFORT_FAMILIES, enabled);
}

/**
 * Capitalize the first letter of an agent name for display, e.g.
 * ``"polly"`` → ``"Polly"``. Server agent names are lowercase slugs;
 * both composers show them capital-first.
 */
export function capitalizeAgentName(name: string): string {
  if (name.length === 0) return name;
  return name.charAt(0).toUpperCase() + name.slice(1);
}

/** A harness or wrapper's product name without a catalog request. */
export function harnessDisplayName(
  harness: string | null | undefined,
  agentName?: string | null,
): string | null {
  const native = nativeCodingAgentForAvailableAgent({
    name: agentName ?? harness ?? "",
    harness: harness ?? null,
  });
  if (native) return native.displayName;
  const value = harness?.trim() || agentName?.trim();
  if (!value) return null;
  if (isAutoHarness(value)) return SMART_ROUTING_LABEL;
  if (Object.hasOwn(BRAIN_HARNESS_LABELS, value)) return BRAIN_HARNESS_LABELS[value];
  if (!harness?.trim() && !/[-_:]/.test(value)) return capitalizeAgentName(value);
  if (value === "openai-agents") return "OpenAI Agents";
  const slug = value.startsWith("acp:") ? value.slice(4) : value;
  return slug.replace(/[-_:]+/g, " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}
