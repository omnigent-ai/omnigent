/**
 * Client helpers, types, and API calls for Multi-AI Huddles.
 */

import { authenticatedFetch } from "./identity";
import { nativeCodingAgentForAvailableAgent } from "./nativeCodingAgents";
import { sendUserMessage } from "./sessionsApi";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import type { Conversation } from "@/hooks/useConversations";
import type { Host } from "@/hooks/useHosts";

export type HuddleMode = "forum" | "competition" | "debate";
export type HuddleStatus =
  | "idle"
  | "running"
  | "paused"
  | "converged"
  | "verdict_reached"
  | "max_rounds_reached"
  | "failed"
  /** A Forum being turned into its last agent's regular session. */
  | "dissolving";
export type HuddleRole = "participant" | "debater" | "judge";
export type HuddleMessageKind = "response" | "pass" | "judge_note" | "verdict" | "error";

export const HUDDLE_LABEL_KEY = "omnigent.huddle";
export const HUDDLE_MODE_LABEL_KEY = "omnigent.huddle.mode";
/** Filled in by session lists from the huddle's state; not a stored label. */
export const HUDDLE_STATUS_LABEL_KEY = "omnigent.huddle.status";
export const HUDDLE_PARENT_ID_LABEL_KEY = "omnigent.huddle.parent_id";
export const MAX_HUDDLE_PARTICIPANTS = 12;
/** The model value of a participant that runs its harness's default model. */
export const HUDDLE_DEFAULT_MODEL = "default";

export interface HuddleUsageBucket {
  input_tokens: number;
  output_tokens: number;
  /** `null` when nothing was priced. */
  total_cost_usd: number | null;
}

/** Combined usage of a huddle's participants; only on the session snapshot. */
export interface HuddleUsage extends HuddleUsageBucket {
  by_participant: Record<string, HuddleUsageBucket>;
}

export interface HuddleParticipant {
  id: string;
  child_session_id?: string | null;
  agent_id?: string | null;
  display_name: string;
  harness: string;
  model: string;
  order: number;
  role: HuddleRole;
  stance?: string | null;
  workspace_subdir?: string | null;
  active: boolean;
  /** Sitting out: skipped by the rounds until resumed. */
  paused?: boolean;
  last_relayed_item_position?: number;
}

export interface HuddleState {
  version: number;
  /** Bumped on every server write; orders a streamed state against a snapshot. */
  revision?: number;
  mode: HuddleMode;
  status: HuddleStatus;
  max_rounds: number;
  current_round: number;
  /** Round counter when the latest user message started this run. */
  run_start_round?: number;
  /** Speakers still owed a turn in the current round. */
  pending_participant_ids?: string[];
  /** Participants whose session is blocked on an approval or question. */
  awaiting_input_participant_ids?: string[];
  winner_participant_id?: string | null;
  last_error?: string | null;
  participants: HuddleParticipant[];
  usage?: HuddleUsage;
  /** Text streamed so far by the turns in flight, by participant; snapshot only. */
  live_text?: Record<string, { round: number; text: string }>;
}

/** Who has the floor: every pending competitor, else the next speaker. */
export function speakingParticipantIds(state: HuddleState): string[] {
  if (state.status !== "running") return [];
  const pending = state.pending_participant_ids ?? [];
  return state.mode === "competition" ? pending : pending.slice(0, 1);
}

/** Rounds started since the latest user message; `max_rounds` bounds this. */
export function roundsUsedInRun(state: HuddleState): number {
  return Math.max(0, state.current_round - (state.run_start_round ?? 0));
}

export interface HuddleMessageMeta {
  participant_id: string;
  display_name: string;
  harness: string;
  model: string;
  role: HuddleRole;
  stance?: string | null;
  round: number;
  kind: HuddleMessageKind;
  child_session_id: string;
  child_item_id?: string | null;
}

export interface HuddleDraftParticipant {
  /** Local key or persisted participant id. */
  localId: string;
  id?: string;
  displayName: string;
  customName: boolean;
  harness: string;
  /** Empty runs the harness's default model. */
  model: string;
  /** The agent the harness runs as; the server picks the built-in one when absent. */
  agentId?: string;
  role: HuddleRole;
  stance: string;
}

export interface HuddleParticipantInput {
  id?: string;
  harness: string;
  model?: string;
  display_name?: string;
  role?: HuddleRole;
  stance?: string | null;
  agent_id?: string;
}

export interface HuddleGitOptions {
  branch_name: string;
  base_branch?: string;
}

export interface CreateHuddlePayload {
  mode: HuddleMode;
  prompt: string;
  participants: HuddleParticipantInput[];
  max_rounds?: number;
  title?: string;
  host_id?: string;
  workspace?: string;
  /** Run the huddle in a new git worktree of `workspace`. */
  git?: HuddleGitOptions;
  project_id?: string;
}

export interface HuddleActionResponse {
  id: string;
  dissolved: boolean;
  session_id?: string | null;
  huddle?: HuddleState | null;
}

export interface PickWinnerResponse {
  winner_participant_id: string;
  child_session_id: string;
}

/** A coding agent a participant can run as on the selected host. */
export interface HuddleAgentOption {
  harness: string;
  label: string;
  agentId: string;
}

/**
 * The coding agents a huddle on *host* can use: the user's native coding
 * agents, minus the ones the host reports as not set up. A host that reports
 * nothing (older hosts) keeps them all.
 */
export function huddleAgentOptions(
  agents: readonly AvailableAgent[],
  host: Pick<Host, "configured_harnesses"> | null | undefined,
): HuddleAgentOption[] {
  const readiness = host?.configured_harnesses ?? null;
  const options: HuddleAgentOption[] = [];
  for (const agent of agents) {
    const harness = nativeCodingAgentForAvailableAgent(agent)?.harness;
    if (!harness || options.some((option) => option.harness === harness)) continue;
    if (readiness && readiness[harness] !== true) continue;
    options.push({ harness, label: agent.display_name || agent.name, agentId: agent.id });
  }
  return options;
}

export function toParticipantInput(participant: HuddleDraftParticipant): HuddleParticipantInput {
  return {
    id: participant.id,
    harness: participant.harness,
    model: participant.model.trim() || undefined,
    display_name: participant.displayName.trim() || undefined,
    role: participant.role,
    stance: participant.role === "debater" ? participant.stance.trim() || null : null,
    agent_id: participant.agentId,
  };
}

export function isHuddleParent(conv: Pick<Conversation, "labels"> | null | undefined): boolean {
  return conv?.labels?.[HUDDLE_LABEL_KEY] === "1";
}

export function isHuddleChild(conv: Pick<Conversation, "labels"> | null | undefined): boolean {
  return Boolean(conv?.labels?.[HUDDLE_PARENT_ID_LABEL_KEY]);
}

export function huddleParentIdOf(
  conv: Pick<Conversation, "labels" | "parent_session_id"> | null | undefined,
): string | null {
  return conv?.labels?.[HUDDLE_PARENT_ID_LABEL_KEY] ?? conv?.parent_session_id ?? null;
}

export function huddleModeOf(
  conv: Pick<Conversation, "labels"> | null | undefined,
): HuddleMode | null {
  const mode = conv?.labels?.[HUDDLE_MODE_LABEL_KEY];
  if (mode === "forum" || mode === "competition" || mode === "debate") return mode;
  return null;
}

export function huddleStatusOf(
  conv: Pick<Conversation, "labels"> | null | undefined,
): HuddleStatus | null {
  const status = conv?.labels?.[HUDDLE_STATUS_LABEL_KEY];
  if (
    status === "idle" ||
    status === "running" ||
    status === "paused" ||
    status === "converged" ||
    status === "verdict_reached" ||
    status === "max_rounds_reached" ||
    status === "failed" ||
    status === "dissolving"
  ) {
    return status;
  }
  return null;
}

const MODE_LABELS: Record<HuddleMode, string> = {
  forum: "Forum",
  competition: "Competition",
  debate: "Debate",
};

const STATUS_LABELS: Record<HuddleStatus, string> = {
  idle: "Idle",
  running: "Running",
  paused: "Paused",
  converged: "Converged",
  verdict_reached: "Verdict reached",
  max_rounds_reached: "Max rounds reached",
  failed: "Failed",
  dissolving: "Converting",
};

/**
 * The sidebar sublabel of a huddle row: `Huddle · Forum · Running` for the
 * huddle itself, the harness for one of its participant sessions.
 */
export function huddleRowLabel(
  conv: Pick<Conversation, "labels" | "harness"> | null | undefined,
): string | null {
  if (isHuddleParent(conv)) {
    const mode = huddleModeOf(conv);
    const status = huddleStatusOf(conv);
    return ["Huddle", mode && MODE_LABELS[mode], status && STATUS_LABELS[status]]
      .filter(Boolean)
      .join(" · ");
  }
  if (isHuddleChild(conv)) return conv?.harness ?? null;
  return null;
}

export function formatModelBaseName(harness: string, model: string): string {
  const named = model && model !== HUDDLE_DEFAULT_MODEL ? model : "";
  const trimmed = (named || harness || "Agent").trim();
  const tail = (trimmed.includes("/") ? trimmed.slice(trimmed.lastIndexOf("/") + 1) : trimmed)
    // `catalog.schema.claude-sonnet-5-5[1m]` names a Claude Sonnet, not its catalog.
    .replace(/^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\.(?=.)/i, "")
    .replace(/\[[^\]]*\]$/, "");
  const tokens = tail.split(/[-_\s]+/).filter(Boolean);
  if (tokens.length === 0) return "Agent";
  return tokens
    .slice(0, 3)
    .map((token) => {
      // An acronym, or a letter-and-digit series name.
      if (/^(?:gpt|ai|o\d)$/i.test(token)) {
        return token.toUpperCase();
      }
      if (/^\d/.test(token)) return token;
      return token.charAt(0).toUpperCase() + token.slice(1);
    })
    .join(" ");
}

/**
 * Recompute auto-indexed names for participants without custom names while
 * keeping explicit custom names intact.
 */
export function reindexDraftParticipants(
  participants: HuddleDraftParticipant[],
): HuddleDraftParticipant[] {
  const usedLower = new Set<string>();
  for (const p of participants) {
    if (p.customName && p.displayName.trim()) {
      usedLower.add(p.displayName.trim().toLowerCase());
    }
  }
  const counters = new Map<string, number>();
  return participants.map((p) => {
    // A name being typed is left alone, even while empty.
    if (p.customName) return p;
    const base =
      p.role === "judge"
        ? `Judge (${formatModelBaseName(p.harness, p.model)})`
        : formatModelBaseName(p.harness, p.model);
    let count = (counters.get(base.toLowerCase()) ?? 0) + 1;
    while (usedLower.has(`${base} #${count}`.toLowerCase())) {
      count += 1;
    }
    counters.set(base.toLowerCase(), count);
    const displayName = p.role === "judge" && count === 1 ? base : `${base} #${count}`;
    usedLower.add(displayName.toLowerCase());
    return { ...p, displayName };
  });
}

let draftCounter = 0;
function nextLocalId(): string {
  draftCounter += 1;
  return `draft_${draftCounter}`;
}

export function newDraftParticipant(
  option: HuddleAgentOption,
  role: HuddleRole = "participant",
): HuddleDraftParticipant {
  return {
    localId: nextLocalId(),
    displayName: "",
    customName: false,
    harness: option.harness,
    model: "",
    agentId: option.agentId,
    role,
    stance: "",
  };
}

/**
 * The starting roster of a mode: distinct coding agents where the host has
 * them, otherwise the first one repeated. Empty when the host has none.
 */
export function buildDefaultDraftParticipants(
  mode: HuddleMode,
  options: readonly HuddleAgentOption[],
): HuddleDraftParticipant[] {
  if (options.length === 0) return [];
  const pick = (index: number) => options[index % options.length];
  const roles: HuddleRole[] =
    mode === "debate" ? ["debater", "debater", "judge"] : ["participant", "participant"];
  return reindexDraftParticipants(
    roles.map((role, index) => newDraftParticipant(pick(index), role)),
  );
}

/**
 * Drop the agents' session rows of every huddle the user has not expanded in
 * the sidebar, so a list holds only the rows it shows.
 */
export function hideCollapsedHuddleRows<Row extends Pick<Conversation, "labels">>(
  rows: readonly Row[],
  expandedHuddleIds: ReadonlySet<string>,
): Row[] {
  return rows.filter((row) => {
    const parentId = row.labels?.[HUDDLE_PARENT_ID_LABEL_KEY];
    return !parentId || expandedHuddleIds.has(parentId);
  });
}

/**
 * Group huddle participant child rows directly beneath their parent huddle row
 * in sidebar display order.
 */
export function orderHuddleRows(rows: Conversation[]): Conversation[] {
  const childrenByParent = new Map<string, Conversation[]>();
  const parentIds = new Set<string>();
  for (const row of rows) {
    if (isHuddleParent(row)) {
      parentIds.add(row.id);
    }
  }
  if (parentIds.size === 0) return rows;

  for (const row of rows) {
    const pid = row.labels?.[HUDDLE_PARENT_ID_LABEL_KEY];
    if (pid && parentIds.has(pid)) {
      const list = childrenByParent.get(pid) ?? [];
      list.push(row);
      childrenByParent.set(pid, list);
    }
  }
  if (childrenByParent.size === 0) return rows;

  const placedChildren = new Set<string>();
  for (const list of childrenByParent.values()) {
    for (const child of list) placedChildren.add(child.id);
  }

  const ordered: Conversation[] = [];
  for (const row of rows) {
    if (placedChildren.has(row.id)) continue;
    ordered.push(row);
    const children = childrenByParent.get(row.id);
    if (children) {
      ordered.push(...children);
    }
  }
  return ordered;
}

async function parseJsonOrThrow<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      const body = (await res.json()) as { detail?: string; error?: { message?: string } };
      message = body.error?.message || body.detail || message;
    } catch {
      // Keep status text fallback
    }
    throw new Error(message);
  }
  return (await res.json()) as T;
}

export async function createHuddle(payload: CreateHuddlePayload): Promise<HuddleActionResponse> {
  const res = await authenticatedFetch("/v1/huddles", {
    method: "POST",
    retryRateLimited: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return parseJsonOrThrow<HuddleActionResponse>(res);
}

/**
 * A Forum drafted with one agent is a regular session: create it with
 * `POST /v1/sessions` and send the prompt as its first message.
 */
export async function createRegularSessionForSoloForum(params: {
  prompt: string;
  participant: HuddleDraftParticipant;
  title?: string;
  hostId?: string;
  workspace?: string;
  git?: HuddleGitOptions;
  projectId?: string;
}): Promise<{ id: string }> {
  const { participant } = params;
  const body: Record<string, unknown> = {
    title: params.title?.trim() || params.prompt.trim().slice(0, 80),
  };
  if (participant.agentId) body.agent_id = participant.agentId;
  else body.harness_override = participant.harness;
  if (participant.model.trim()) body.model_override = participant.model.trim();
  if (params.hostId) body.host_id = params.hostId;
  if (params.workspace) body.workspace = params.workspace;
  if (params.git) body.git = params.git;
  if (params.projectId) body.project_id = params.projectId;
  const res = await authenticatedFetch("/v1/sessions", {
    method: "POST",
    retryRateLimited: true,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const created = await parseJsonOrThrow<{ id: string }>(res);
  // Throws when the message is refused, so a silent no-op session never opens.
  await sendUserMessage(created.id, params.prompt.trim());
  return created;
}

export async function postHuddleMessage(
  huddleId: string,
  prompt: string,
): Promise<HuddleActionResponse> {
  const res = await authenticatedFetch(`/v1/huddles/${encodeURIComponent(huddleId)}/messages`, {
    method: "POST",
    // A late resend could act after the user moved on; they retry from the error shown.
    retryRateLimited: false,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ prompt }),
  });
  return parseJsonOrThrow<HuddleActionResponse>(res);
}

export async function pauseHuddle(huddleId: string): Promise<HuddleActionResponse> {
  const res = await authenticatedFetch(`/v1/huddles/${encodeURIComponent(huddleId)}/pause`, {
    method: "POST",
    // A late resend could act after the user moved on; they retry from the error shown.
    retryRateLimited: false,
  });
  return parseJsonOrThrow<HuddleActionResponse>(res);
}

/** Have one agent sit out the rounds, or rejoin them; allowed while the huddle runs. */
export async function setHuddleParticipantPaused(
  huddleId: string,
  participantId: string,
  paused: boolean,
): Promise<HuddleActionResponse> {
  const res = await authenticatedFetch(
    `/v1/huddles/${encodeURIComponent(huddleId)}/participants/${encodeURIComponent(participantId)}`,
    {
      method: "PATCH",
      retryRateLimited: true,
      replaces: `huddle:${huddleId}:participant:${participantId}:paused`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paused }),
    },
  );
  return parseJsonOrThrow<HuddleActionResponse>(res);
}

export async function resumeHuddle(huddleId: string): Promise<HuddleActionResponse> {
  const res = await authenticatedFetch(`/v1/huddles/${encodeURIComponent(huddleId)}/resume`, {
    method: "POST",
    // A late resend could act after the user moved on; they retry from the error shown.
    retryRateLimited: false,
  });
  return parseJsonOrThrow<HuddleActionResponse>(res);
}

export async function updateHuddleConfig(
  huddleId: string,
  patch: { max_rounds?: number; participants?: HuddleParticipantInput[] },
): Promise<HuddleActionResponse> {
  const res = await authenticatedFetch(`/v1/huddles/${encodeURIComponent(huddleId)}/config`, {
    method: "PATCH",
    retryRateLimited: true,
    replaces: `huddle:${huddleId}:config`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  return parseJsonOrThrow<HuddleActionResponse>(res);
}

export async function callDebateVerdict(huddleId: string): Promise<HuddleActionResponse> {
  const res = await authenticatedFetch(`/v1/huddles/${encodeURIComponent(huddleId)}/verdict`, {
    method: "POST",
    // A late resend could act after the user moved on; they retry from the error shown.
    retryRateLimited: false,
  });
  return parseJsonOrThrow<HuddleActionResponse>(res);
}

export async function pickCompetitionWinner(
  huddleId: string,
  participantId: string,
): Promise<PickWinnerResponse> {
  const res = await authenticatedFetch(`/v1/huddles/${encodeURIComponent(huddleId)}/winner`, {
    method: "POST",
    // A late resend could act after the user moved on; they retry from the error shown.
    retryRateLimited: false,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ participant_id: participantId }),
  });
  return parseJsonOrThrow<PickWinnerResponse>(res);
}
