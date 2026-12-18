/** UI-only session capability gates, derived from the live session snapshot. */

export const SANDBOX_SWITCH_HOST_UNSUPPORTED =
  "Switching hosts is not supported for this sandbox session yet.";
export const SESSION_ACTIONS_LOADING = "Checking session capabilities…";
export const SESSION_ACTIONS_UNAVAILABLE =
  "Unable to check session capabilities. Reload to try again.";

export interface SessionActionSource {
  labels?: Record<string, string | null> | null;
  /** Session snapshot shape. */
  hostId?: string | null;
  /** Sidebar ConversationSummary wire shape. */
  host_id?: string | null;
}

export function sessionActionRestrictions(
  session: SessionActionSource | null | undefined,
  host?: { sandbox_provider?: string | null },
): { switchHostDisabledReason?: string } {
  // The embedded deployment derives this marker regardless of provider. It is
  // distinct from core `host_type: managed` launches.
  const managedSource = session?.labels?.["omnigent.host_type"] === "managed";
  return {
    switchHostDisabledReason:
      managedSource || host?.sandbox_provider ? SANDBOX_SWITCH_HOST_UNSUPPORTED : undefined,
  };
}

const CLAUDE_NATIVE_WRAPPER = "claude-code-native-ui";
const CODEX_NATIVE_WRAPPER = "codex-native-ui";
const PI_NATIVE_WRAPPER = "pi-native-ui";
const DEVIN_NATIVE_WRAPPER = "devin-native-ui";

// Reasoning-effort ladder per server ``EffortFamily`` (``/v1/harnesses`` →
// ``capabilities.effort``). Mirrors ``omnigent/util/reasoning_effort.py``;
// ``codex-native`` is per-model and ``none`` has no ladder, so neither is here.
// ``ultra`` is omitted from ``pi`` as it aliases to ``max``.
const EFFORT_FAMILY_LEVELS: Readonly<Record<string, readonly string[]>> = {
  anthropic: ["low", "medium", "high", "xhigh", "max"],
  openai: ["none", "minimal", "low", "medium", "high", "xhigh"],
  gemini: ["low", "medium", "high"],
  copilot: ["low", "medium", "high", "xhigh"],
  pi: ["none", "minimal", "low", "medium", "high", "xhigh", "max"],
};

/**
 * The effort ladder a harness's declared effort family offers.
 *
 * :param family: ``capabilities.effort`` from ``/v1/harnesses``, e.g.
 *     ``"anthropic"``; ``null`` / unknown / ``"none"`` yield no ladder.
 * :returns: Ordered effort ids, empty when the family has no ladder.
 */
export function effortLevelsForFamily(family: string | null | undefined): readonly string[] {
  return (family && EFFORT_FAMILY_LEVELS[family]) || [];
}

/** Boolean capability keys published by `/v1/harnesses`. */
export type HarnessCapabilityKey =
  | "streaming"
  | "interrupt"
  | "images"
  | "steering"
  | "live_queue"
  | "compaction"
  | "subagents"
  | "workspace_file_mentions";

/** Human-readable labels for declared harness capabilities. */
export const HARNESS_CAPABILITY_LABELS: Readonly<Record<HarnessCapabilityKey, string>> = {
  streaming: "Streaming",
  interrupt: "Interrupt",
  images: "Images",
  steering: "Steering",
  live_queue: "Live queue",
  compaction: "Compaction",
  subagents: "Sub-agents",
  workspace_file_mentions: "File mentions",
};

const CAPABILITY_LABEL_ORDER: readonly HarnessCapabilityKey[] = [
  "streaming",
  "interrupt",
  "images",
  "steering",
  "live_queue",
  "compaction",
  "subagents",
  "workspace_file_mentions",
];

/** Declared capability profile for the Copilot SDK harness. */
export const COPILOT_CAPABILITIES: Readonly<{
  effort: "copilot";
  effortLevels: readonly string[];
  flags: Readonly<Record<HarnessCapabilityKey, boolean>>;
}> = {
  effort: "copilot",
  effortLevels: EFFORT_FAMILY_LEVELS.copilot,
  flags: {
    streaming: true,
    interrupt: true,
    images: true,
    steering: true,
    live_queue: true,
    compaction: true,
    subagents: true,
    workspace_file_mentions: true,
  },
};

/** Ordered labels for every capability flag enabled in `capabilities`. */
export function capabilityLabelsForHarness(
  capabilities: Partial<Record<HarnessCapabilityKey, boolean | null>> | null | undefined,
): string[] {
  if (!capabilities) return [];
  return CAPABILITY_LABEL_ORDER.filter((key) => capabilities[key] === true).map(
    (key) => HARNESS_CAPABILITY_LABELS[key],
  );
}

/**
 * Fail-closed gate for Web UI reasoning-effort controls.
 *
 * :param session: Session or sidebar row carrying labels. ``null`` or missing
 *     labels fail closed.
 * :param effortFamily: The declared effort family of the session's harness,
 *     supplied only for a NON-native harness (claude-sdk, codex, …) whose
 *     effort rides the session's ``reasoning_effort`` into the SDK executor.
 *     Native harnesses keep the wrapper-label gate below and must pass
 *     ``null`` so a label-less native session does not gain a control its
 *     bridge cannot honor.
 * :returns: True for native sessions with Web UI effort controls, and for a
 *     top-level label-less session whose harness family has an effort ladder.
 *     cursor-native is intentionally excluded: its effort lives on the /model
 *     picker's per-model "Tab to modify" axis and a model switch resets it to
 *     that model's default, so a Web UI effort dial would silently diverge from
 *     the TUI. cursor-native supports model switching only for now.
 */
export function supportsEffortControl(
  session:
    | {
        labels?: Record<string, string | null> | null;
        harness?: string | null;
        parentSessionId?: string | null;
      }
    | null
    | undefined,
  effortFamily: string | null = null,
): boolean {
  const wrapper = session?.labels?.["omnigent.wrapper"];
  if (
    wrapper === CLAUDE_NATIVE_WRAPPER ||
    wrapper === CODEX_NATIVE_WRAPPER ||
    wrapper === PI_NATIVE_WRAPPER ||
    // Devin has no --effort flag: effort is a model-variant suffix the executor
    // recombines and re-applies via /model, so the in-chat effort dial is live.
    wrapper === DEVIN_NATIVE_WRAPPER ||
    (wrapper == null && session?.harness === "codex-native")
  ) {
    return true;
  }
  // A sub-agent child takes no input of its own, so it gets no dial even when
  // its harness family has a ladder; a missing session stays fail-closed.
  return (
    session != null &&
    wrapper == null &&
    session.parentSessionId == null &&
    effortLevelsForFamily(effortFamily).length > 0
  );
}

type LabelSource = { labels?: Record<string, string | null> | null } | null | undefined;

/** Identify a canonical role label; UI callers also check live Factory availability. */
export function isFactoryRoleSession(session: LabelSource): boolean {
  return !!session?.labels?.["omnigent.project_identity_id"]?.trim();
}

/**
 * Resolve a structural read-only reason from session labels.
 *
 * The live session snapshot is checked first because child sessions do
 * not appear in the sidebar list and because labels can change after
 * initial navigation (for example ``sys_session_close`` marks a child
 * ``omnigent.closed=true``). The sidebar row is only a fallback.
 *
 * @param activeSession - Live session snapshot, if loaded.
 * @param activeConv - Sidebar/session-list row fallback.
 * @returns Placeholder text for the composer when the session is
 *   structurally read-only, or ``null`` when normal permissions apply.
 */
export function readOnlyReasonForSessionLabels(
  activeSession: LabelSource,
  activeConv: LabelSource,
): string | null {
  const wrapper =
    activeSession?.labels?.["omnigent.wrapper"] ?? activeConv?.labels?.["omnigent.wrapper"];
  const closed =
    activeSession?.labels?.["omnigent.closed"] ?? activeConv?.labels?.["omnigent.closed"];
  if (closed === "true") {
    const nickname =
      activeSession?.labels?.["omnigent.codex_native.agent_nickname"] ??
      activeConv?.labels?.["omnigent.codex_native.agent_nickname"];
    const resumeSupported =
      (activeSession ?? activeConv)?.labels?.["omnigent.codex_native.side_chat_resume"] === "true";
    if (wrapper !== "codex-native-ui-subagent" || nickname !== "Side chat" || !resumeSupported) {
      return "This sub-agent session is closed";
    }
  }
  if (wrapper === "claude-code-native-ui-subagent") {
    return "Claude Code sub-agents are read-only";
  }
  return null;
}
