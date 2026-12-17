import type { HarnessReadiness } from "@/lib/harnessSetup";
import { nativeCodingAgentForHarness } from "@/lib/nativeCodingAgents";

// Persisted, app-global preference for which brain harness override the
// new-session landing composer starts on, keyed by agent id.
//
// Bundle agents (e.g. Polly, Debby) let the user pick a brain harness
// (claude-sdk, openai-agents, …) that overrides the agent spec's default.
// This store remembers the last pick per agent so returning users start on
// the harness they used last. A stale value (harness removed server-side)
// is sent as `harness_override` and rejected by the server at create time.
const STORAGE_KEY = "omnigent:last-harness-by-agent";

type HarnessMap = Record<string, string>;

function readMap(): HarnessMap {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return {};
    const parsed: unknown = JSON.parse(raw);
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out: HarnessMap = {};
    for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof v === "string") out[k] = v;
    }
    return out;
  } catch {
    return {};
  }
}

/**
 * Read the last brain-harness override for `agentId`. Returns `null` when
 * nothing is stored, on a server render, or when storage is inaccessible.
 */
export function readLastHarness(agentId: string | null | undefined): string | null {
  if (!agentId) return null;
  return readMap()[agentId] ?? null;
}

/** The part of an agent that limits which brain harnesses a session may pick. */
export interface HarnessAllowlistAgent {
  harness: string | null;
  allowed_harnesses?: readonly string[];
}

/**
 * Whether `harness` is a pick `agent` allows: its declared harness, or one in
 * its `allowed_harnesses`. An agent without that list allows every harness.
 * A bare `acp` entry admits every `acp:<name>` agent, matching the server.
 */
export function agentAllowsHarness(
  agent: HarnessAllowlistAgent | undefined,
  harness: string,
): boolean {
  const allowed = agent?.allowed_harnesses;
  if (!allowed?.length) return true;
  if (harness === agent?.harness || allowed.includes(harness)) return true;
  return harness.startsWith("acp:") && allowed.includes("acp");
}

/**
 * The harness override `agent` would launch with. A pick the agent doesn't
 * allow, such as one remembered before its spec changed, reads as `null`.
 */
export function allowedHarnessPick(
  agent: HarnessAllowlistAgent | undefined,
  harness: string | null,
): string | null {
  return harness !== null && agentAllowsHarness(agent, harness) ? harness : null;
}

/**
 * Persist `harness` as the user's last brain-harness pick for `agentId`.
 * Pass `null` to clear the override (the agent will use its spec default).
 */
export function writeLastHarness(agentId: string | null | undefined, harness: string | null): void {
  if (typeof window === "undefined" || !agentId) return;
  try {
    const map = readMap();
    if (harness === null) {
      const { [agentId]: _removedHarness, ...remainingHarnesses } = map;
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(remainingHarnesses));
    } else {
      map[agentId] = harness;
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(map));
    }
  } catch {
    // localStorage quota or access errors shouldn't break the composer.
  }
}

export interface HarnessPreferenceCandidate<T = unknown> {
  harness: string;
  readiness: HarnessReadiness;
  value: T;
}

export type HarnessPreferenceResolutionSource = "preferred" | "default" | "fallback" | "none";

export interface HarnessPreferenceResolution<T = unknown> {
  candidate: HarnessPreferenceCandidate<T> | null;
  source: HarnessPreferenceResolutionSource;
  preferredHarness: string | null;
  rejectedPreference: HarnessPreferenceCandidate<T> | null;
}

function sameHarness(left: string, right: string): boolean {
  const leftSpec = nativeCodingAgentForHarness(left);
  const rightSpec = nativeCodingAgentForHarness(right);
  if (leftSpec && rightSpec) return leftSpec.key === rightSpec.key;
  return left === right;
}

/**
 * Choose a New Session harness from picker-ordered candidates.
 *
 * A runnable explicit preference wins, including native aliases. Otherwise the
 * first runnable candidate is the deterministic fallback. Candidate order stays
 * owned by the caller so product ranking and recency remain presentation policy.
 */
export function resolveHarnessPreference<T>(
  candidates: readonly HarnessPreferenceCandidate<T>[],
  preferredHarness: string | null | undefined,
): HarnessPreferenceResolution<T> {
  const preferred = preferredHarness?.trim() || null;
  const preferredCandidate = preferred
    ? (candidates.find((candidate) => sameHarness(candidate.harness, preferred)) ?? null)
    : null;
  if (preferredCandidate?.readiness.selectable) {
    return {
      candidate: preferredCandidate,
      source: "preferred",
      preferredHarness: preferred,
      rejectedPreference: null,
    };
  }

  const canFallback = preferredCandidate === null || preferredCandidate.readiness.fallbackRelevant;
  const candidate = canFallback
    ? (candidates.find((entry) => entry.readiness.selectable) ?? null)
    : null;
  return {
    candidate,
    source: candidate === null ? "none" : preferred === null ? "default" : "fallback",
    preferredHarness: preferred,
    rejectedPreference: preferredCandidate,
  };
}
