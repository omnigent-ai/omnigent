/**
 * Requirements checklist for getting a harness ready to run on a host.
 *
 * The New Chat "Set up" dialog renders the steps this returns. The step
 * descriptors are authored by the server (``/v1/harnesses`` → ``setup_steps``)
 * so the UI can't drift from the real install/login commands; this module just
 * marks each step done/todo from the host's readiness map. Later milestones
 * (API key, gateway) add step kinds server-side and appear here for free.
 */

import { isAutoHarness, type SetupStepWire } from "@/lib/agentLabels";
import type { Host } from "@/hooks/useHosts";
import { isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";

/** Whether a step is satisfied, still needed, or not locally determinable. */
export type SetupStepStatus = "done" | "todo" | "unknown";

/**
 * A server setup step resolved against a host's readiness.
 *
 * Carries the server's descriptor (title/detail/action/command) plus a
 * ``status`` derived from the host's ``configured_harnesses`` value:
 * ``done`` / ``todo`` for steps the host can assess (``status_key`` set), or
 * ``unknown`` for steps it can't (rendered as an informational instruction,
 * not a tracked ✓/○ — e.g. Pi's API-key step).
 */
export interface ResolvedSetupStep {
  kind: string;
  title: string;
  detail: string;
  /** ``"install"`` (one-click), ``"command"`` (run on host), ``"setup"`` (omni setup). */
  action: string;
  command: string | null;
  status: SetupStepStatus;
  /** The harness id to POST for a one-click install (``action === "install"``). */
  harness: string;
}

export type HarnessReadinessState = "available" | "unavailable" | "broken" | "setup-required";

/** Oldest tmux native terminals accept (mirrors `MIN_TMUX_VERSION` in `omnigent/util/tmux_compat.py`). */
export const MIN_TMUX_VERSION = "3.3";

export type HarnessReadinessReason =
  | "ready"
  | "readiness-unknown"
  | "harness-unavailable"
  | "host-unavailable"
  | "binary-missing"
  | "cli-unresponsive"
  | "needs-auth"
  | "unconfigured"
  | "version-too-low"
  | "tmux-unavailable"
  | "readiness-error";

export interface HarnessReadinessExplanation {
  label: string;
  description: string;
}

export type HarnessCredentialKind = "isaac" | "personal";

export const HARNESS_CREDENTIAL_COPY: Record<HarnessCredentialKind, HarnessReadinessExplanation> = {
  isaac: {
    label: "Isaac",
    description: "Databricks-managed credential via the Unity Gateway",
  },
  personal: {
    label: "Personal subscription",
    description: "Your own plan (e.g. Claude Pro/Max, ChatGPT Plus)",
  },
};

/** Missing-credential detail shown for a harness on a host. */
export function missingHarnessCredentialCopy(
  harness: string,
  harnessName: string,
  hostName: string,
): string {
  const canonicalHarness = canonicalNativeHarness(harness);
  const credential = isCodexHarness(harness)
    ? "ChatGPT account or API key"
    : canonicalHarness === "claude-native" || canonicalHarness === "claude"
      ? "Claude subscription or API key"
      : harnessCredentialFamily(harness) !== null
        ? "API key or gateway credential"
        : "credentials";
  return `No ${credential} on ${hostName}, so new sessions can’t use ${harnessName}.`;
}

export interface HarnessReadiness {
  state: HarnessReadinessState;
  reason: HarnessReadinessReason;
  selectable: boolean;
  /** A different harness on the same host may recover this condition. */
  fallbackRelevant: boolean;
  explanation: HarnessReadinessExplanation | null;
}

function harnessReadinessResult(
  state: HarnessReadinessState,
  reason: HarnessReadinessReason,
  fallbackRelevant: boolean,
  explanation: HarnessReadinessExplanation | null,
): HarnessReadiness {
  return {
    state,
    reason,
    selectable: state === "available",
    fallbackRelevant,
    explanation,
  };
}

/** Resolve selection and fallback behavior from one host readiness value. */
export function harnessReadinessOnHost(
  harness: string | null | undefined,
  host: Host | undefined | null,
): HarnessReadiness {
  if (!harness) {
    return harnessReadinessResult("unavailable", "harness-unavailable", true, {
      label: "Harness unavailable",
      description: "This agent does not resolve to a runnable harness.",
    });
  }
  if (!host || host.status !== "online") {
    return harnessReadinessResult("unavailable", "host-unavailable", false, {
      label: "Host unavailable",
      description: "Connect an online host before starting a session.",
    });
  }

  const configured = host.configured_harnesses;
  if (!configured || !(harness in configured)) {
    return harnessReadinessResult("available", "readiness-unknown", false, null);
  }

  const availability = configured[harness];
  if (availability === true) {
    return harnessReadinessResult("available", "ready", false, null);
  }
  if (availability === "version-too-low") {
    return harnessReadinessResult("broken", "version-too-low", true, {
      label: "Harness is outdated",
      description: "Update this harness before starting a session with it.",
    });
  }
  if (availability === "tmux-unavailable") {
    return harnessReadinessResult("setup-required", "tmux-unavailable", true, {
      label: "tmux is required",
      description: `Install tmux ${MIN_TMUX_VERSION} or newer on the selected host, then check again.`,
    });
  }
  if (availability === "binary-missing") {
    return harnessReadinessResult("setup-required", "binary-missing", true, {
      label: "Harness is not installed",
      description: "Install this harness on the selected host before using it.",
    });
  }
  // The host found the CLI but its version check timed out; the host still
  // launches it, so warn without blocking selection.
  if (availability === "cli-unresponsive") {
    return harnessReadinessResult("available", "cli-unresponsive", false, {
      label: "Harness CLI did not respond",
      description:
        "The selected host found this harness's CLI, but it did not answer a version check. " +
        "Sessions may fail to start until the CLI responds.",
    });
  }
  if (availability === "needs-auth") {
    if (isSdkHarness(harness)) {
      // Advisory only for the in-process SDK harnesses: the host daemon
      // cannot see agent-level credentials (an agent spec's `executor.auth`),
      // and the daemon's launch gate stays ungated for them, so a
      // `needs-auth` SDK agent may still authenticate successfully. Keep the
      // row selectable; the picker badge and composer notice (driven by
      // harnessUnavailableReasonOnHost) still warn before launch.
      return harnessReadinessResult("available", "needs-auth", false, {
        label: "Authentication may be required",
        description:
          "The selected host reports no credentials for this harness. " +
          "Launching may fail unless the agent supplies its own.",
      });
    }
    return harnessReadinessResult("setup-required", "needs-auth", true, {
      label: "Authentication required",
      description: "Sign in or add credentials on the selected host before using this harness.",
    });
  }
  if (availability === false) {
    return harnessReadinessResult("setup-required", "unconfigured", true, {
      label: "Setup required",
      description: "Set up this harness on the selected host before using it.",
    });
  }
  return harnessReadinessResult("broken", "readiness-error", true, {
    label: "Harness is not working",
    description: "The selected host reported a harness readiness error.",
  });
}

/** The in-process SDK harness spellings the daemon reports readiness for
 *  (mirrors `_SDK_HARNESSES` + its alias spellings in
 *  `omnigent/onboarding/harness_readiness.py`). Their launch gate is never
 *  blocked host-side — agent-level credentials are invisible to the daemon —
 *  so their `needs-auth` readiness is an advisory warning, not a gate. */
const SDK_HARNESSES = new Set([
  "claude-sdk",
  "claude_sdk",
  "claude",
  "openai-agents",
  "openai-agents-sdk",
  "agents_sdk",
  "antigravity",
  "agy",
  "google-antigravity",
]);

/** Whether *harness* is an in-process SDK harness spelling. */
export function isSdkHarness(harness: string): boolean {
  return SDK_HARNESSES.has(harness);
}

/** Whether `harness` is a Codex spelling. */
export function isCodexHarness(harness: string): boolean {
  return harness === "codex" || harness === "codex-native" || harness === "native-codex";
}

/** Sigil used to invoke a skill in *harness*: `$` for codex-native, `/` for all others. */
export function skillInvocationPrefix(harness: string | null | undefined): "$" | "/" {
  return harness === "codex-native" ? "$" : "/";
}

/**
 * Text that runs skill *name* when typed in *harness*'s terminal: `$name` in Codex, `/skill:name`
 * in Pi, `/name` elsewhere. Pi's skill catalog already names its skills `skill:<name>`.
 */
export function nativeSkillCommand(harness: string | null | undefined, name: string): string {
  if (harness === "pi-native") return `/skill:${name}`;
  return `${skillInvocationPrefix(harness)}${name}`;
}

/** Whether the harness runs leading-`!` input as a shell command; exact ids, as routed. */
export function supportsNativeShellInput(harness: string | null | undefined): boolean {
  return harness === "claude-native" || harness === "codex-native";
}

export function isNativeCursorHarness(harness: string): boolean {
  return harness === "cursor-native" || harness === "native-cursor";
}

/** Whether *harness* is an OpenCode spelling (bare, native, or reversed). */
export function isNativeOpenCodeHarness(harness: string): boolean {
  return harness === "opencode-native" || harness === "native-opencode" || harness === "opencode";
}

/**
 * Why *harness* can't run on *host* right now, or ``null`` when it's ready
 * (or readiness is unknown / no host selected). Drives the picker "needs setup"
 * badge and the composer notice; the setup dialog uses the fuller
 * {@link resolveSetupSteps}.
 */
export function harnessUnavailableReasonOnHost(
  harness: string | null | undefined,
  host: Host | undefined | null,
): string | null {
  if (!harness || !host?.configured_harnesses) return null;
  const availability = host.configured_harnesses[harness];
  if (availability === false) {
    if (isCodexHarness(harness)) return "binary-missing";
    return "unconfigured";
  }
  // Installed-but-not-ready CLI harnesses report a structured string;
  // "version-too-low" and "cli-unresponsive" can surface for any CLI harness,
  // and "tmux-unavailable" for a native harness on a host without a usable tmux.
  if (
    availability === "binary-missing" ||
    availability === "cli-unresponsive" ||
    availability === "needs-auth" ||
    availability === "version-too-low" ||
    availability === "tmux-unavailable"
  ) {
    return availability;
  }
  // Any other string from a newer/older server still means "not ready";
  // show a generic warning rather than silently treating it as available.
  if (typeof availability === "string") {
    return "unconfigured";
  }
  // Missing key on a host that DOES report readiness (a non-empty map): the host
  // can't launch this harness — its runner has no catalog row for it, e.g. a host
  // predating a newly-added harness (jcode on a pre-jcode host, which reports
  // devin/grok but omits jcode). Treat it as unconfigured so "hide unconfigured"
  // hides it, instead of failing open and offering a harness the host can't run.
  // Excludes the client-only Smart Routing "auto" sentinels: the daemon never
  // reports a readiness key for those, so they must stay selectable and unbadged.
  // An absent/empty map still fails open (the guard above, plus the size check),
  // so a host that reports no readiness at all is never emptied out.
  if (
    availability === undefined &&
    !isAutoHarness(harness) &&
    Object.keys(host.configured_harnesses).length > 0
  ) {
    return "unconfigured";
  }
  return null;
}

/**
 * Whether *harness* is reported not-ready on *host*. Gates the "needs setup"
 * badge in the picker rows and the composer notice.
 */
export function harnessUnconfiguredOnHost(
  harness: string | null | undefined,
  host: Host | undefined | null,
): boolean {
  return harnessUnavailableReasonOnHost(harness, host) !== null;
}

/**
 * Whether *host* can't list *harness*'s models before launch. A CLI that missed
 * its version check still launches, so its catalog stays loadable.
 */
export function hostModelCatalogBlocked(
  harness: string | null | undefined,
  host: Host | undefined | null,
): boolean {
  const reason = harnessUnavailableReasonOnHost(harness, host);
  return reason !== null && reason !== "cli-unresponsive";
}

/**
 * Amber-badge text for a not-ready harness in the picker rows.
 *
 * When the setup feature is OFF this is the label — per-reason, matching the
 * pre-feature UI. When the feature is ON the picker shows a single "needs
 * setup" label instead (the specific reason + fix live in the setup dialog),
 * so callers pass ``collapsed`` to get that. Keeping both here means the
 * flag-off path renders byte-for-byte the original text.
 */
export function harnessWarningBadgeText(reason: string | null, collapsed = false): string {
  if (collapsed) return "needs setup";
  if (reason === "binary-missing") return "binary missing";
  if (reason === "needs-auth") return "needs auth";
  if (reason === "version-too-low") return "outdated";
  if (reason === "cli-unresponsive") return "not responding";
  if (reason === "tmux-unavailable") return "needs tmux";
  return "needs setup";
}

/**
 * Whether the server will install *harness* onto a host from the UI.
 *
 * True only when the feature is on, the host is online, and the server lists
 * this harness id (bare or native spelling) in ``installable_harnesses`` —
 * matching the install route's allowlist, so the UI never offers an install the
 * server would reject.
 */
export function harnessInstallableOnHost(
  info: ServerInfo | "loading",
  harness: string | null | undefined,
  host: Host | undefined | null,
): boolean {
  return (
    info !== "loading" &&
    isFeatureEnabled(info, "harness_install") &&
    !!harness &&
    info.installable_harnesses.includes(harness) &&
    host?.status === "online"
  );
}

/**
 * The provider family a UI-authable *harness* configures, or ``null`` when the
 * harness isn't one the UI authenticates. Mirrors the backend's harness→family
 * resolution: Claude → anthropic, Codex → openai, Pi → anthropic (its preferred
 * fallback family). The single source of truth for "which harnesses the UI can
 * authenticate" — {@link harnessAuthableOnHost} keys off a non-null result, and
 * the credential form scopes host-wide detected credentials to this family so
 * the adopt affordance can't offer (and persist) a cross-family key — e.g. an
 * Anthropic key for Codex.
 */
export function harnessCredentialFamily(harness: string | null | undefined): string | null {
  if (!harness) return null;
  if (["claude", "claude-native", "native-claude"].includes(harness)) return "anthropic";
  if (["codex", "codex-native", "native-codex"].includes(harness)) return "openai";
  if (["pi", "pi-native", "native-pi"].includes(harness)) return "anthropic";
  return null;
}

/**
 * The provider families whose detected credentials a harness can *adopt*.
 *
 * Usually the harness's own family (Claude → anthropic, Codex → openai). Pi is
 * the exception: it consumes BOTH anthropic and openai (it has no CLI login and
 * routes through either), and the daemon adopts a detected credential under its
 * OWN detected family — so a host with only ``$OPENAI_API_KEY`` can still back
 * Pi. Scoping the adopt filter to this set (not the single write-default family)
 * surfaces that affordance while still keeping a cross-family key off a harness
 * that can't use it (e.g. an Anthropic key for Codex). Empty when the harness
 * isn't UI-authable.
 */
export function harnessCredentialAdoptFamilies(harness: string | null | undefined): string[] {
  const family = harnessCredentialFamily(harness);
  if (family === null) return [];
  if (["pi", "pi-native", "native-pi"].includes(harness as string)) return ["anthropic", "openai"];
  return [family];
}

/**
 * Whether the UI can write a credential for *harness* on *host* (the M3 auth
 * form vs. a copy-command signpost). True only when the feature is on, the host
 * is online, and the harness is one whose credential omnigent owns (Claude /
 * Codex / Pi). Mirrors the server's UI-auth allowlist so the form never posts a
 * credential the route would reject.
 */
export function harnessAuthableOnHost(
  info: ServerInfo | "loading",
  harness: string | null | undefined,
  host: Host | undefined | null,
): boolean {
  return (
    info !== "loading" &&
    isFeatureEnabled(info, "harness_install") &&
    harnessCredentialFamily(harness) !== null &&
    host?.status === "online"
  );
}

/**
 * Resolve a server step's done/todo status from the host's readiness value.
 *
 * The host reports one availability per harness — ``true`` (ready),
 * ``"needs-auth"`` (installed, not signed in), ``"binary-missing"`` / ``false``
 * (not installed). Each step's ``status_key`` says which sub-state it tracks:
 * ``"installed"`` is done once the binary is present (anything but not-installed);
 * ``"authed"`` is done only when fully ready, or when the only thing missing is
 * tmux (the host reports ``"tmux-unavailable"`` only for an otherwise ready
 * harness). A ``null`` key isn't locally determinable → ``"unknown"``
 * (informational).
 */
function stepStatus(
  statusKey: string | null,
  availability: boolean | string | undefined,
): SetupStepStatus {
  if (statusKey === null || availability === undefined) return "unknown";
  const notInstalled =
    availability === false ||
    availability === "binary-missing" ||
    availability === "version-too-low";
  if (statusKey === "installed") return notInstalled ? "todo" : "done";
  if (statusKey === "authed") {
    return availability === true || availability === "tmux-unavailable" ? "done" : "todo";
  }
  return "unknown";
}

/**
 * Combine the server's ordered setup steps for *harness* with the host's
 * readiness into a resolved checklist for the setup dialog.
 *
 * @param serverSteps The ``setup_steps`` the server published for this harness.
 * @param harness The harness id the session declares, e.g. ``"codex-native"``.
 * @param host The selected host (its ``configured_harnesses`` supplies status).
 * @returns Ordered resolved steps; ``[]`` when the harness has no descriptor.
 */
export function resolveSetupSteps(
  serverSteps: SetupStepWire[] | undefined,
  harness: string | null | undefined,
  host: Host | undefined | null,
): ResolvedSetupStep[] {
  if (!harness) return [];
  const availability = host?.configured_harnesses?.[harness];
  const resolved: ResolvedSetupStep[] = (serverSteps ?? []).map((step) => ({
    kind: step.kind,
    title: step.title,
    detail: step.detail,
    action: step.action,
    command: step.command,
    status: stepStatus(step.status_key, availability),
    harness,
  }));
  // tmux is a host prerequisite with no server step, so add it while it's the blocker.
  if (availability === "tmux-unavailable") {
    resolved.push({
      kind: "tmux",
      title: `Install tmux ${MIN_TMUX_VERSION} or newer`,
      detail:
        "Native terminals run in tmux on the host. On Linux, use your package manager. " +
        "If Omnigent still can't find tmux after you install it, quit and reopen the Omnigent app.",
      action: "command",
      command: "brew install tmux",
      status: "todo",
      harness,
    });
  }
  // Drop steps whose status the host can't determine (status_key: null, e.g.
  // Pi/Qwen's credential step) WHEN there's a trackable step to anchor on.
  // Showing an untrackable step pre-install and then having it vanish once the
  // binary lands (the harness reports "ready") is more confusing than never
  // showing it. But never drop the *only* step — a non-installable harness's
  // sole "run omni setup" step must still render.
  const trackable = resolved.filter((s) => s.status !== "unknown");
  return trackable.length > 0 ? trackable : resolved;
}
