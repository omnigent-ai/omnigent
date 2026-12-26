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
    "request-review": "manual",
    skip: "full-access",
    plan: "read-only",
    "accept-edits": "edit-automatic",
    auto: "automatic",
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

// agy's own mode, which automations call Default; no picker lists it.
const AGY_NATIVE_HARNESS_DEFAULT_MODE: NativeHarnessMode = {
  value: "default",
  label: "Agent default",
  description: "Auto, or your saved agy mode",
  args: [],
};

// The agy modes a Factory role offers besides Ask every time. Each pins agy's mode and keeps
// Tool Permission at request-review, which otherwise follows the user's saved settings.
// Keep aligned with PERMISSION_LAUNCH_ARGS in permission_modes.py.
export const AGY_NATIVE_ROLE_ONLY_MODES: NativeHarnessMode[] = [
  {
    value: "plan",
    label: "Plan",
    description: "Researches and plans first; asks before each edit and command",
    args: ["--mode", "plan", "--settings", '{"toolPermission":"request-review"}'],
  },
  {
    value: "accept-edits",
    label: "Accept edits",
    description: "Edits workspace files without asking; asks before each command",
    args: ["--mode", "accept-edits", "--settings", '{"toolPermission":"request-review"}'],
  },
  {
    value: "auto",
    label: "Auto",
    description: "Runs edits and sandboxed commands; agy’s reviewer or you approve the rest",
    args: ["--mode", "auto", "--settings", '{"toolPermission":"request-review"}'],
  },
];

// Antigravity (agy) permission toggle. Without a mode flag agy starts in Auto or the
// user's saved mode, so "Ask every time" pins Request review with session-only
// settings. Keep aligned with PERMISSION_LAUNCH_ARGS in permission_modes.py.
export const AGY_NATIVE_DEFAULT_SKIP_MODE = "request-review";
export const AGY_NATIVE_SKIP_VALUE = "skip";
export const AGY_NATIVE_SKIP_MODES: NativeHarnessMode[] = [
  {
    value: "request-review",
    label: "Ask every time",
    description: "Asks before each file edit and command",
    args: ["--settings", '{"agentMode":"","toolPermission":"request-review"}'],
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
export function nativePermissionOptions(harness: string | null | undefined) {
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

/** An automation's permission choices: New Chat's, plus agy's own mode, which Default names. */
export function scheduledPermissionOptions(harness: string | null | undefined) {
  return harness === "antigravity-native"
    ? [AGY_NATIVE_HARNESS_DEFAULT_MODE, ...AGY_NATIVE_SKIP_MODES]
    : nativePermissionOptions(harness);
}

/** *mode* when New Chat's agy toggle offers it, else Ask every time. */
export function agyToggleMode(mode: string | null | undefined): string {
  return (
    AGY_NATIVE_SKIP_MODES.find((option) => option.value === mode)?.value ??
    AGY_NATIVE_DEFAULT_SKIP_MODE
  );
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
      return AGY_NATIVE_HARNESS_DEFAULT_MODE.value;
    case "devin-native":
      return DEVIN_NATIVE_DEFAULT_PERMISSION_MODE;
    case "genie":
      return GENIE_DEFAULT_PERMISSION_MODE;
    default:
      return null;
  }
}
