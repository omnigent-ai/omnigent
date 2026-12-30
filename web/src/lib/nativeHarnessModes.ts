// Native-harness permission / approval / execution mode tables, shared by the
// new-session dialog and the fork dialog so the option lists, CLI-flag
// mappings, and default values can't drift between the two surfaces.
//
// Native CLI entries map to `terminal_launch_args`; empty args keep the CLI default.
// Genie uses typed session-create and automation fields instead.

import {
  CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE,
  CLAUDE_NATIVE_PERMISSION_MODES,
} from "@/lib/claudePermissionMode";
import { codexApprovalModeFromSession } from "@/lib/codexApprovalMode";
import { nativeCodingAgentForWrapper, WRAPPER_LABEL_KEY } from "@/lib/nativeCodingAgents";

/** One selectable mode: value + label + blurb + the CLI flags it maps to. */
export interface NativeHarnessMode {
  value: string;
  label: string;
  description: string;
  args: string[];
}

export type PermissionModeConcept =
  "manual" | "automatic" | "edit-automatic" | "read-only" | "deny" | "full-access" | "default";

const PERMISSION_MODE_CONCEPTS: Record<string, Record<string, PermissionModeConcept>> = {
  "claude-native": {
    default: "manual",
    auto: "automatic",
    acceptEdits: "edit-automatic",
    plan: "read-only",
    dontAsk: "deny",
    bypassPermissions: "full-access",
  },
  "codex-native": {
    default: "manual",
    "ask-for-approval": "manual",
    "approve-for-me": "automatic",
    "full-access": "full-access",
    "read-only": "read-only",
    bypass: "full-access",
  },
  "cursor-native": {
    default: "manual",
    "auto-review": "automatic",
    plan: "read-only",
    ask: "read-only",
    yolo: "full-access",
  },
  "antigravity-native": {
    default: "manual",
    skip: "full-access",
  },
  "devin-native": {
    normal: "manual",
    "accept-edits": "edit-automatic",
    smart: "automatic",
    dangerous: "full-access",
  },
  genie: {
    "ask-for-approval": "manual",
    "approve-for-me": "automatic",
    "full-access": "full-access",
  },
};

const NATIVE_HARNESS_ALIASES: Record<string, string> = {
  "native-claude": "claude-native",
  "native-codex": "codex-native",
  "native-pi": "pi-native",
  "native-cursor": "cursor-native",
  "native-antigravity": "antigravity-native",
  "agy-native": "antigravity-native",
  "native-agy": "antigravity-native",
};

export function canonicalNativeHarness(harness: string): string {
  return Object.hasOwn(NATIVE_HARNESS_ALIASES, harness) ? NATIVE_HARNESS_ALIASES[harness] : harness;
}

/** Canonical key used by host account metadata and login/logout routes. */
export function harnessAccountKey(harness: string): string {
  const canonical = canonicalNativeHarness(harness);
  if (canonical.endsWith("-native")) return canonical.slice(0, -"-native".length);
  if (canonical.startsWith("native-")) return canonical.slice("native-".length);
  return canonical;
}

/** Shared permission concept for presentation across native harness vocabularies. */
export function permissionModeConcept(
  harness: string | null | undefined,
  value: string | null | undefined,
): PermissionModeConcept {
  if (!harness || !value) return "default";
  const canonicalHarness = canonicalNativeHarness(harness);
  return PERMISSION_MODE_CONCEPTS[canonicalHarness]?.[value] ?? "default";
}

// Antigravity (agy) permission control. agy exposes exactly ONE pre-emptive
// knob — `--dangerously-skip-permissions`, an all-or-nothing bypass — with no
// per-tool equivalent of acceptEdits/plan, so this is a two-value toggle rather
// than Claude's graded selector. "default" sends no flags and leaves agy's own
// request-review prompt in place. Keep in sync with `agy --help`.
export const AGY_NATIVE_DEFAULT_SKIP_MODE = "default";
export const AGY_NATIVE_SKIP_VALUE = "skip";
export const AGY_NATIVE_SKIP_MODES: NativeHarnessMode[] = [
  {
    value: "default",
    label: "Ask every time",
    description: "Prompts before each tool runs",
    args: [],
  },
  {
    value: "skip",
    label: "Skip permissions",
    description: "Runs everything; no prompts or safety checks",
    args: ["--dangerously-skip-permissions"],
  },
];

// The Auto Harness's Permissions vocabulary: Default only. No cross-harness
// permission mapping exists, so the row stays locked and the create call sends
// no override — each CLI keeps the machine's own configuration.
export const AUTO_PERMISSION_MODE = {
  value: CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE,
  label: "Default",
  description: "The picked harness keeps its own configured permissions",
} as const;
export const AUTO_PERMISSION_MODE_OPTIONS = [AUTO_PERMISSION_MODE] as const;

// Smart Routing's approval choice on servers that start it in the routed
// harness's automatic-review mode. Manual opts the create out, and the server
// starts the routed CLI in its explicit manual mode instead of the CLI's default.
export const SMART_ROUTING_AUTO_REVIEW = "auto-review";
export const SMART_ROUTING_MANUAL = "manual";
export type SmartRoutingApproval = typeof SMART_ROUTING_AUTO_REVIEW | typeof SMART_ROUTING_MANUAL;
export const SMART_ROUTING_APPROVAL_OPTIONS: readonly {
  value: SmartRoutingApproval;
  label: string;
}[] = [
  { value: SMART_ROUTING_AUTO_REVIEW, label: "Auto review" },
  { value: SMART_ROUTING_MANUAL, label: "Manual" },
];

// Cursor execution modes. "default" sends no flags; other values map to CLI
// args passed via terminal_launch_args. Keep in sync with `cursor-agent --help`.
export const CURSOR_NATIVE_DEFAULT_EXEC_MODE = "default";
export const CURSOR_NATIVE_EXEC_MODES: NativeHarnessMode[] = [
  {
    value: "default",
    label: "Default",
    description: "Normal agent mode; prompts before running commands",
    args: [],
  },
  {
    value: "auto-review",
    label: "Auto-review",
    description: "Smart Auto: auto-runs safe tool calls and prompts for the rest",
    args: ["--auto-review"],
  },
  {
    value: "plan",
    label: "Plan",
    description: "Read-only planning; analyzes and proposes plans, no edits",
    args: ["--mode", "plan"],
  },
  {
    value: "ask",
    label: "Ask",
    description: "Q&A style; explains and answers questions (read-only)",
    args: ["--mode", "ask"],
  },
  {
    value: "yolo",
    label: "Yolo",
    description: "Runs everything without prompts or safety checks",
    args: ["--yolo"],
  },
];

// Devin's own permission vocabulary (`devin --help`), deliberately NOT Claude's:
// Devin's rungs differ, and it reads them from `--permission-mode`. "auto" is
// Devin's own default, so it sends no flag. Keep in sync with `devin --help`.
// Values are Devin's CANONICAL names (it also accepts `auto` for `normal` and
// `bypass`/`yolo` for `dangerous`), because a mid-session switch stores the mode
// the pane confirmed — which is always the canonical one.
export const DEVIN_NATIVE_DEFAULT_PERMISSION_MODE = "normal";
export const DEVIN_NATIVE_PERMISSION_MODES: NativeHarnessMode[] = [
  {
    value: "normal",
    label: "Normal",
    description: "Auto-approves read-only tools; prompts for anything else",
    args: [],
  },
  {
    value: "accept-edits",
    label: "Accept edits",
    description: "Also auto-approves edits inside the workspace",
    args: ["--permission-mode", "accept-edits"],
  },
  {
    value: "smart",
    label: "Smart",
    description: "Also auto-runs actions a fast model judges safe",
    args: ["--permission-mode", "smart"],
  },
  {
    value: "dangerous",
    label: "Dangerous",
    description: "Auto-approves every tool, with no prompts",
    args: ["--permission-mode", "dangerous"],
  },
];

// Pi has no approval of its own; Omnigent's ask mode (Factory roles only) adds it.
// Keep aligned with PERMISSION_LAUNCH_ARGS in omnigent/native/permission_modes.py.
export const PI_NATIVE_PERMISSION_MODES: NativeHarnessMode[] = [
  {
    value: "ask",
    label: "Ask before Pi’s changes",
    description:
      "Asks before Pi’s tools that change things, every shell command, new sessions and filing on another board; other tools follow Omnigent policy",
    args: ["--omnigent-approval=ask"],
  },
];

// Create-time Codex approval presets. "default" sends no flags, so Codex uses
// its built-in default or the user's Codex config. The others use the labels of
// Codex's `/permissions` popup (omnigent/codex_approval_modes.py), so the
// running-session picker shows the same name the session was created with.
// Keep in sync with https://developers.openai.com/codex/agent-approvals-security
export const CODEX_NATIVE_DEFAULT_APPROVAL_MODE = "default";
export const CODEX_NATIVE_APPROVAL_MODES: NativeHarnessMode[] = [
  {
    value: "default",
    label: "Default",
    description: "Codex's default permissions, or your Codex config",
    args: [],
  },
  {
    value: "ask-for-approval",
    label: "Ask for approval",
    description: "Read/edit/run in the workspace; approval for the internet or external edits",
    args: [
      "--sandbox",
      "workspace-write",
      "--ask-for-approval",
      "on-request",
      "-c",
      'approvals_reviewer="user"',
    ],
  },
  {
    value: "approve-for-me",
    label: "Approve for me",
    description: "Only asks for actions detected as potentially unsafe",
    args: [
      "--sandbox",
      "workspace-write",
      "--ask-for-approval",
      "on-request",
      "-c",
      'approvals_reviewer="auto_review"',
    ],
  },
  {
    value: "full-access",
    label: "Full Access",
    description: "Edit any file and access the internet without approval",
    args: ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
  },
  {
    value: "read-only",
    label: "Read Only",
    description: "Read files only; approval required to edit files or access the internet",
    args: ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
  },
];

// Genie's own `/permissions` rows. A session with no mode runs in Full Access.
// The server maps a typed create mode to launch args in permission_modes.py.
export const GENIE_DEFAULT_PERMISSION_MODE = "full-access";
export const GENIE_PERMISSION_MODES: NativeHarnessMode[] = [
  {
    value: "ask-for-approval",
    label: "Ask for approval",
    description: "Edit and run in the workspace; asks before internet access or edits elsewhere",
    args: ["--genie-permission-mode", "ask-for-approval"],
  },
  {
    value: "approve-for-me",
    label: "Approve for me",
    description: "Genie's reviewer approves low-risk actions outside the workspace for you",
    args: ["--genie-permission-mode", "approve-for-me"],
  },
  {
    value: "full-access",
    label: "Full Access",
    description: "Edit any file and access the internet without approval",
    args: ["--genie-permission-mode", "full-access"],
  },
];

/**
 * The `permission_mode` a session create sends for a Genie pick, or undefined for Full Access.
 * Codex shares the picker state, so a value that isn't a Genie row asks rather than widening.
 */
export function genieCreatePermissionMode(mode: string): string | undefined {
  const picked = GENIE_PERMISSION_MODES.some((option) => option.value === mode)
    ? mode
    : "ask-for-approval";
  return picked === GENIE_DEFAULT_PERMISSION_MODE ? undefined : picked;
}

// Conversation-label key for the DANGEROUS codex full-bypass opt-in. When
// set to "1" the runner launches Codex with
// `--dangerously-bypass-approvals-and-sandbox` (no approval prompts, no
// command sandbox) — see omnigent.stores.conversation_store
// CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY. Stored as a label (cheap thread
// metadata) so it survives reload. Mutually exclusive in spirit with the
// approval-mode presets above: when bypass is on the runner strips any
// `--sandbox` / `--ask-for-approval` flags those presets would emit.
export const CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY = "omnigent.codex_native.bypass_sandbox";
// Bypass is the most-permissive Codex approval stance — presented as a 4th
// option in the Codex approval dropdown (Codex only; OpenCode shares the
// presets above but has no bypass). It rides as a conversation label, not
// terminal_launch_args, so its `args` are empty and it's handled specially.
export const CODEX_NATIVE_BYPASS_APPROVAL_VALUE = "bypass";
export const CODEX_NATIVE_BYPASS_APPROVAL_OPTION: NativeHarnessMode = {
  value: "bypass",
  label: "Bypass approvals & sandbox",
  description: "Runs Codex with no approval prompts and no command sandbox",
  args: [],
};

/**
 * Modes that skip the approval prompt. Automations offer them only on servers that
 * advertise scheduled_task_approval_skipping_modes. Mirrors omnigent/native/permission_modes.py.
 */
export const APPROVAL_SKIPPING_PERMISSION_MODES: ReadonlySet<string> = new Set([
  "bypassPermissions",
  "dontAsk",
  "full-access",
  "bypass",
  "yolo",
  "skip",
  "dangerous",
]);

/**
 * Mode a new automation starts with. Nobody watches an automation's turns, so a
 * mode that asks would stall them; the user can still pick another one.
 */
export const NEW_AUTOMATION_PERMISSION_MODES: Readonly<Record<string, string>> = {
  "claude-native": "auto",
  "codex-native": "approve-for-me",
  // Genie's reviewer needs Genie 0.6.0 or later; an older Genie asks instead.
  genie: "approve-for-me",
};

/** Create-time permission choices shared by New Chat and automations. */
export function nativePermissionOptions(
  harness: string | null | undefined,
): (Omit<NativeHarnessMode, "args"> & { args?: string[] })[] {
  switch (harness) {
    case "claude-native":
      return CLAUDE_NATIVE_PERMISSION_MODES;
    case "codex-native":
      return [...CODEX_NATIVE_APPROVAL_MODES, CODEX_NATIVE_BYPASS_APPROVAL_OPTION];
    case "cursor-native":
      return CURSOR_NATIVE_EXEC_MODES;
    case "antigravity-native":
      return AGY_NATIVE_SKIP_MODES;
    case "devin-native":
      return DEVIN_NATIVE_PERMISSION_MODES;
    case "genie":
      return GENIE_PERMISSION_MODES;
    default:
      return [];
  }
}

export interface SessionPermissionSource {
  harness?: string | null;
  labels?: Record<string, string | null> | null;
  terminalLaunchArgs?: readonly string[] | null;
}

function lastOptionValue(args: readonly string[], flags: readonly string[]): string | null {
  let value: string | null = null;
  for (let index = 0; index < args.length; index += 1) {
    const arg = args[index];
    if (flags.includes(arg)) {
      const next = args[index + 1];
      if (next !== undefined && !next.startsWith("-")) {
        value = next;
        index += 1;
      } else {
        value = null;
      }
    } else if (flags.some((flag) => arg.startsWith(`${flag}=`))) {
      value = arg.slice(arg.indexOf("=") + 1);
    }
  }
  return value;
}

function hasCodexProfileFlag(args: readonly string[]): boolean {
  return args.some(
    (arg) =>
      arg === "--profile" || arg === "-p" || arg.startsWith("--profile=") || arg.startsWith("-p="),
  );
}

function codexLaunchPermissionMode(args: readonly string[]): string | null {
  if (args.includes("--dangerously-bypass-approvals-and-sandbox")) return "bypass";
  if (hasCodexProfileFlag(args)) return null;
  const sandboxOption = lastOptionValue(args, ["--sandbox", "-s"]);
  const approvalOption = lastOptionValue(args, ["--ask-for-approval", "-a"]);
  let sandboxConfig: string | null = null;
  let approvalConfig: string | null = null;
  let reviewer: string | null = null;
  for (let index = 0; index < args.length; index += 1) {
    const arg = args[index];
    let config: string | null = null;
    if (arg === "-c" || arg === "--config") {
      const next = args[index + 1];
      if (next !== undefined && !next.startsWith("-")) {
        config = next;
        index += 1;
      }
    } else if (arg.startsWith("-c=") || arg.startsWith("--config=")) {
      config = arg.slice(arg.indexOf("=") + 1);
    }
    if (!config) continue;
    const separator = config.indexOf("=");
    if (separator < 0) continue;
    const key = config.slice(0, separator).trim();
    const value = config
      .slice(separator + 1)
      .trim()
      .replace(/^["']|["']$/g, "");
    if (key === "sandbox_mode") sandboxConfig = value;
    if (key === "approval_policy") approvalConfig = value;
    if (key === "approvals_reviewer") reviewer = value;
  }
  const sandbox = sandboxOption ?? sandboxConfig;
  const approval = approvalOption ?? approvalConfig;
  if (sandbox === "danger-full-access" && approval === "never") return "full-access";
  if (approval !== "on-request") return null;
  if (sandbox === "read-only") return "read-only";
  if (sandbox === "workspace-write") {
    if (reviewer === "auto_review") return "approve-for-me";
    if (reviewer === "user") return "ask-for-approval";
  }
  return null;
}

/** A source's confirmed permission mode; approval-skipping labels alone are not trusted. */
export function sessionPermissionMode(
  session: SessionPermissionSource | null | undefined,
): { harness: string; mode: string } | null {
  if (!session) return null;
  const harness = session.harness
    ? canonicalNativeHarness(session.harness)
    : nativeCodingAgentForWrapper(session.labels?.[WRAPPER_LABEL_KEY])?.harness;
  if (!harness) return null;
  const launchArgs = session.terminalLaunchArgs ?? [];
  const terminator = launchArgs.indexOf("--");
  const args = terminator < 0 ? launchArgs : launchArgs.slice(0, terminator);
  const valid = (mode: string | null): mode is string =>
    mode !== null && nativePermissionOptions(harness).some((option) => option.value === mode);
  let mode: string | null = null;
  switch (harness) {
    case "claude-native": {
      const reported = session.labels?.["omnigent.claude_native.permission_mode"];
      if (reported === "unknown") return { harness, mode: "default" };
      if (reported && ["default", "auto", "acceptEdits", "plan"].includes(reported)) {
        return { harness, mode: reported };
      }
      mode = args.includes("--dangerously-skip-permissions")
        ? "bypassPermissions"
        : lastOptionValue(args, ["--permission-mode"]);
      break;
    }
    case "codex-native": {
      const reported = codexApprovalModeFromSession(session);
      const launched =
        session.labels?.[CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY] === "1"
          ? "bypass"
          : codexLaunchPermissionMode(args);
      if (
        launched === "bypass" &&
        (!reported || reported === "full-access" || reported === "bypass")
      ) {
        return { harness, mode: "bypass" };
      }
      if (hasCodexProfileFlag(args)) return null;
      if (
        reported &&
        CODEX_NATIVE_APPROVAL_MODES.some(
          (option) => option.value === reported && option.value !== "default",
        )
      ) {
        if (reported === "full-access") {
          return launched === reported ? { harness, mode: reported } : null;
        }
        return launched === null || launched === reported ? { harness, mode: reported } : null;
      }
      mode = launched;
      break;
    }
    case "cursor-native":
      mode = args.includes("--yolo")
        ? "yolo"
        : args.includes("--auto-review")
          ? "auto-review"
          : lastOptionValue(args, ["--mode"]);
      break;
    case "antigravity-native":
      mode = args.includes("--dangerously-skip-permissions") ? "skip" : null;
      break;
    case "devin-native":
      mode = lastOptionValue(args, ["--permission-mode"]);
      break;
    case "genie":
      mode = lastOptionValue(args, ["--genie-permission-mode"]);
      break;
  }
  return valid(mode) ? { harness, mode } : null;
}

function isUnflaggedPermissionDefault(harness: string, mode: string): boolean {
  return (
    (["codex-native", "cursor-native", "antigravity-native"].includes(harness) &&
      mode === "default") ||
    (harness === "devin-native" && mode === "normal")
  );
}

/** Keep the exact same-harness mode, or its unambiguous cross-harness counterpart. */
export function inheritedPermissionMode(
  sourceHarness: string,
  sourceMode: string,
  targetHarness: string | null | undefined,
): string | null {
  const source = canonicalNativeHarness(sourceHarness);
  const target = targetHarness ? canonicalNativeHarness(targetHarness) : null;
  if (
    !nativePermissionOptions(source).some((option) => option.value === sourceMode) ||
    nativePermissionOptions(target).length === 0
  )
    return null;
  if (source === target) return sourceMode;
  if (isUnflaggedPermissionDefault(source, sourceMode)) return null;
  const concept = PERMISSION_MODE_CONCEPTS[source]?.[sourceMode];
  if (!concept || !target) return null;
  if (target === "claude-native" && concept === "manual") return "default";
  if (target === "codex-native" && concept === "manual") return "ask-for-approval";
  if (target === "codex-native" && concept === "full-access") return "full-access";
  if (target === "cursor-native" && concept === "read-only") return "plan";
  const matches = Object.entries(PERMISSION_MODE_CONCEPTS[target] ?? {})
    .filter(
      ([mode, modeConcept]) =>
        modeConcept === concept && !isUnflaggedPermissionDefault(target, mode),
    )
    .map(([mode]) => mode);
  return matches.length === 1 ? matches[0] : null;
}

/** The mode the composer previews while the server resolves inheritance at creation. */
export function inheritedPermissionModeForSession(
  session: SessionPermissionSource | null | undefined,
  targetHarness: string | null | undefined,
): string | null {
  const source = sessionPermissionMode(session);
  return source ? inheritedPermissionMode(source.harness, source.mode, targetHarness) : null;
}

/** The named mode each harness starts in by default, e.g. Codex's "default". */
export function nativeDefaultPermissionMode(harness: string | null | undefined): string | null {
  switch (harness) {
    case "claude-native":
      return CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE;
    case "codex-native":
      return CODEX_NATIVE_DEFAULT_APPROVAL_MODE;
    case "cursor-native":
      return CURSOR_NATIVE_DEFAULT_EXEC_MODE;
    case "antigravity-native":
      return AGY_NATIVE_DEFAULT_SKIP_MODE;
    case "devin-native":
      return DEVIN_NATIVE_DEFAULT_PERMISSION_MODE;
    case "genie":
      return GENIE_DEFAULT_PERMISSION_MODE;
    default:
      return null;
  }
}
