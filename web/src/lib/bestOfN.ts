/**
 * Launch independent worktree attempts and verify membership before keeping one.
 * Only the server-set group label proves membership; the editable attempts
 * label is just a lookup hint.
 */
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { nativeDisplayNameForAgent, nativeWrapperLabelsForAgent } from "@/lib/nativeCodingAgents";
import { randomUUID } from "@/lib/randomUUID";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { ApiError, createSession, postEvent, updateSession } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { splitWorktreePath } from "@/lib/worktreePaths";

export const BEST_OF_N_MIN_ATTEMPTS = 2;
/** The session grid shows at most four sessions. */
export const BEST_OF_N_MAX_ATTEMPTS = 4;
export const BEST_OF_N_GROUP_LABEL = "omnigent.best_of_n.group";
export const BEST_OF_N_ATTEMPTS_LABEL = "omnigent.best_of_n.attempts";
/** Set by the server on a run's sessions once a Keep is accepted: the kept attempt's id. */
export const BEST_OF_N_KEPT_LABEL = "omnigent.best_of_n.kept";

/**
 * The repository new attempt worktrees branch from: the source repository of
 * a server-created worktree, else the workspace itself.
 *
 * @param workspace - A session's workspace, e.g. "/Users/a/proj-worktrees/fix".
 * @returns e.g. "/Users/a/proj".
 */
export function bestOfNRepository(workspace: string): string {
  const trimmed = workspace.replace(/\/+$/, "") || workspace;
  return splitWorktreePath(trimmed)?.repo ?? trimmed;
}

function branchSlug(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 24)
    .replace(/-+$/, "");
}

/**
 * The worktree branch for one attempt, e.g. "best-of-n-1a2b3c4d-2-codex".
 *
 * @param groupId - The run's group id.
 * @param index - Zero-based attempt index.
 * @param agentLabel - The attempt's agent name, for readability.
 */
export function bestOfNBranchName(groupId: string, index: number, agentLabel: string): string {
  const slug = branchSlug(agentLabel);
  return `best-of-n-${groupId}-${index + 1}${slug ? `-${slug}` : ""}`;
}

/** The ids of every attempt in a session's best-of-N run, itself included. */
export function bestOfNAttemptIds(labels: Record<string, string> | null | undefined): string[] {
  const raw = labels?.[BEST_OF_N_ATTEMPTS_LABEL];
  if (!raw || !labels?.[BEST_OF_N_GROUP_LABEL]) return [];
  return [...new Set(raw.split(",").map((id) => id.trim()))].filter(Boolean);
}

/** The other attempts "Keep this attempt" archives; empty when the session is not an attempt. */
export function otherBestOfNAttemptIds(
  sessionId: string,
  labels: Record<string, string> | null | undefined,
): string[] {
  const ids = bestOfNAttemptIds(labels);
  return ids.includes(sessionId) ? ids.filter((id) => id !== sessionId) : [];
}

/** One attempt to start: its agent, and any launch options of its own. */
export interface BestOfNAttemptInput {
  agent: AvailableAgent;
  /** Model to pin, e.g. "claude-opus-4-7". */
  modelOverride?: string;
  /** Effort to pin, e.g. "high". */
  reasoningEffort?: string;
  /** Native CLI flags, e.g. a permission mode. */
  terminalLaunchArgs?: string[];
  labels?: Record<string, string>;
}

export interface BestOfNLaunchInput {
  /** The owned session the run starts from; attempts join its family. */
  sourceSessionId: string;
  hostId: string;
  /** The source session's checkout; each attempt's worktree is a new worktree of its repository. */
  sourceCheckout: string;
  /** Ref every worktree branches from; blank uses the source checkout's current commit. */
  baseBranch?: string;
  prompt: string;
  /** One entry per attempt; the same agent may appear more than once. */
  attempts: readonly BestOfNAttemptInput[];
}

export interface BestOfNAttemptFailure {
  agentName: string;
  message: string;
}

export interface BestOfNLaunchResult {
  groupId: string;
  /** Created attempts, in the order they were given. */
  sessionIds: string[];
  /** Attempts that were not created, or whose task was not delivered. */
  failures: BestOfNAttemptFailure[];
}

function errorMessage(error: unknown): string {
  return error instanceof Error && error.message ? error.message : "Unknown error";
}

/**
 * Create one worktree session per attempt, link them as one run, and send each
 * the same task. Attempts are independent: one failing doesn't stop the rest.
 */
export async function launchBestOfN(input: BestOfNLaunchInput): Promise<BestOfNLaunchResult> {
  const groupId = randomUUID().replace(/-/g, "").slice(0, 8);
  const baseBranch = input.baseBranch?.trim() || undefined;
  const names = input.attempts.map(
    ({ agent }) => agent.display_name || nativeDisplayNameForAgent(agent),
  );
  const failures: BestOfNAttemptFailure[] = [];
  const attempts: { id: string; agentName: string }[] = [];
  // One at a time: concurrent `git worktree add` runs in one repository can
  // race on its config lock.
  /* oxlint-disable no-await-in-loop */
  for (const [index, { agent, labels, ...launchOptions }] of input.attempts.entries()) {
    try {
      const session = await createSession(agent.id, [], {
        ...launchOptions,
        siblingSourceId: input.sourceSessionId,
        hostId: input.hostId,
        workspace: input.sourceCheckout,
        git: { branchName: bestOfNBranchName(groupId, index, names[index]), baseBranch },
        title: `Attempt ${index + 1} · ${names[index]}`,
        labels: {
          ...labels,
          ...nativeWrapperLabelsForAgent(agent),
          [BEST_OF_N_GROUP_LABEL]: groupId,
        },
      });
      attempts.push({ id: session.id, agentName: names[index] });
    } catch (error) {
      failures.push({ agentName: names[index], message: errorMessage(error) });
    }
  }
  /* oxlint-enable no-await-in-loop */
  const sessionIds = attempts.map((attempt) => attempt.id);
  const attemptsLabel = sessionIds.join(",");
  // Link every attempt to the others and send each the task, all in parallel.
  const steps = await Promise.all(
    attempts.map(({ id }) =>
      Promise.allSettled([
        postEvent(id, {
          type: "message",
          data: {
            role: "user",
            content: [{ type: "input_text", text: input.prompt }],
            stable_id: randomUUID().replace(/-/g, ""),
          },
        }),
        updateSession(id, { labels: { [BEST_OF_N_ATTEMPTS_LABEL]: attemptsLabel } }),
      ]),
    ),
  );
  steps.forEach(([sent, linked], index) => {
    const { agentName } = attempts[index];
    if (sent.status === "rejected")
      failures.push({ agentName, message: `The task wasn't sent: ${errorMessage(sent.reason)}` });
    // A policy-denied task resolves without starting a turn; the attempt stays.
    else if (sent.value.denied)
      failures.push({ agentName, message: "A policy blocked the task, so no turn started." });
    if (linked.status === "rejected")
      failures.push({
        agentName,
        message: `It isn't linked to the other attempts: ${errorMessage(linked.reason)}`,
      });
  });
  return { groupId, sessionIds, failures };
}

export interface VerifiedAttempt {
  id: string;
  title: string;
}

export interface KeepableRun {
  /** The run's id, from the kept attempt's group label. */
  groupId: string;
  /** The kept attempt is itself archived, e.g. another tab kept a different one. */
  keptArchived: boolean;
  /**
   * The run's current choice: an active attempt recording itself as kept, else
   * the choice recorded on this attempt; null before any Keep.
   */
  keptBy: string | null;
  /** Owned, active attempts of the same run, safe to archive. */
  others: VerifiedAttempt[];
}

/** A lookup that proves the session is gone or not the viewer's, not a passing failure. */
function confirmsExclusion(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 403 || error.status === 404);
}

/**
 * Resolve owned, active peers carrying the kept attempt's group label; reject
 * inconclusive lookups so a partial list is never treated as the whole run.
 *
 * @param keptId - The attempt being kept.
 * @param fetchSession - Reads one session, e.g. `getSessionSlim`.
 * @returns The run, or null when the session is not an attempt the viewer can read.
 */
export async function keepableRun(
  keptId: string,
  fetchSession: (id: string) => Promise<Session>,
): Promise<KeepableRun | null> {
  let kept: Session;
  try {
    kept = await fetchSession(keptId);
  } catch (error) {
    if (confirmsExclusion(error)) return null;
    throw error;
  }
  const groupId = kept.labels?.[BEST_OF_N_GROUP_LABEL];
  if (kept.id !== keptId || !groupId) return null;
  const ids = otherBestOfNAttemptIds(keptId, kept.labels);
  const lookups = await Promise.allSettled(ids.map((id) => fetchSession(id)));
  const others: VerifiedAttempt[] = [];
  let winner: string | null = null;
  lookups.forEach((lookup, index) => {
    if (lookup.status === "rejected") {
      if (confirmsExclusion(lookup.reason)) return;
      throw lookup.reason;
    }
    const session = lookup.value;
    if (
      session.id === ids[index] &&
      session.labels?.[BEST_OF_N_GROUP_LABEL] === groupId &&
      session.archived !== true &&
      isOwnerLevel(session.permissionLevel ?? null)
    ) {
      others.push({ id: session.id, title: session.title || session.id });
      // A Keep labels its own attempt, which an attempt archived earlier never saw.
      if (session.labels?.[BEST_OF_N_KEPT_LABEL] === session.id) winner = session.id;
    }
  });
  return {
    groupId,
    keptArchived: kept.archived === true,
    keptBy: winner ?? (kept.labels?.[BEST_OF_N_KEPT_LABEL] || null),
    others,
  };
}
