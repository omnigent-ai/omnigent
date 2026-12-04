import type { ServerInfo } from "./capabilities";

export const SERVER_INFO_OFFLINE_FALLBACK: ServerInfo = {
  accounts_enabled: false,
  single_user: false,
  login_url: null,
  needs_setup: false,
  databricks_features: false,
  managed_sandboxes_enabled: false,
  sandbox_provider: null,
  sandbox_providers: [],
  enabled_connections: [],
  sharing_mode: "on",
  public_sharing_enabled: true,
  server_version: null,
  smart_routing_enabled: false,
  smart_routing_sources: { external: false, oss: false },
  features: {},
  harness_install_enabled: false,
  installable_harnesses: [],
  dictation_available: false,
  scheduled_task_worktrees: false,
  archive_worktree_cleanup: false,
  branding: null,
};

/**
 * Whether *info* is a stalled probe's offline stand-in, not the server's answer.
 * It carries no picker curation, so New Chat treats it like a pending probe.
 */
export function isBootFallbackInfo(info: ServerInfo | "loading"): boolean {
  return info === SERVER_INFO_OFFLINE_FALLBACK;
}

/** How long a boot probe may stall before its fallback stands in. */
export const BOOT_PROBE_TIMEOUT_MS = 1500;

export type BootProbeOutcome = "resolved" | "rejected" | "timeout";

/**
 * Return the probe or its deadline fallback, observing only the winning outcome.
 * A resolved probe may contain a caller-handled failure, so it is not an HTTP
 * success signal. Late results remain available through the original promise.
 */
export function withBootTimeout<T>(
  settled: Promise<T>,
  fallback: T,
  timeoutMs = BOOT_PROBE_TIMEOUT_MS,
  onOutcome?: (outcome: BootProbeOutcome) => void,
): Promise<T> {
  let timeout: ReturnType<typeof setTimeout>;
  const timer = new Promise<{ value: T; outcome: BootProbeOutcome }>((resolve) => {
    timeout = setTimeout(() => resolve({ value: fallback, outcome: "timeout" }), timeoutMs);
  });
  void settled.then(
    () => clearTimeout(timeout),
    () => clearTimeout(timeout),
  );
  return Promise.race([
    settled.then((value) => ({ value, outcome: "resolved" as const })),
    timer,
  ]).then(
    ({ value, outcome }) => {
      onOutcome?.(outcome);
      return value;
    },
    (error: unknown) => {
      onOutcome?.("rejected");
      throw error;
    },
  );
}

export function createBootServerInfo(
  settled: Promise<ServerInfo>,
  timeoutMs = BOOT_PROBE_TIMEOUT_MS,
  onOutcome?: (outcome: BootProbeOutcome) => void,
): { initial: Promise<ServerInfo>; settled: Promise<ServerInfo> } {
  return {
    initial: withBootTimeout(settled, SERVER_INFO_OFFLINE_FALLBACK, timeoutMs, onOutcome),
    settled,
  };
}
