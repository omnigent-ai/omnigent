import { getCachedServerInfo, subscribeServerInfo, type ServerInfo } from "./capabilities";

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
  comment_sharing_enabled: false,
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

/**
 * Race a boot probe against a timeout so first paint never waits on a
 * stalled server: whichever settles first wins, and `fallback` stands in
 * when the probe is too slow. The timer is cleared once the probe settles
 * so a fast boot doesn't leave a pending handle behind (which would hold
 * the event loop open in tests).
 */
export function withBootTimeout<T>(
  settled: Promise<T>,
  fallback: T,
  timeoutMs = BOOT_PROBE_TIMEOUT_MS,
): Promise<T> {
  let timeout: ReturnType<typeof setTimeout>;
  const timer = new Promise<T>((resolve) => {
    timeout = setTimeout(() => resolve(fallback), timeoutMs);
  });
  void settled.then(
    () => clearTimeout(timeout),
    () => clearTimeout(timeout),
  );
  return Promise.race([settled, timer]);
}

export function createBootServerInfo(
  settled: Promise<ServerInfo>,
  timeoutMs = BOOT_PROBE_TIMEOUT_MS,
): { initial: Promise<ServerInfo>; settled: Promise<ServerInfo> } {
  return {
    initial: withBootTimeout(settled, SERVER_INFO_OFFLINE_FALLBACK, timeoutMs),
    settled,
  };
}

/**
 * Feed *setInfo* the boot probe's answer, then every later one (a retry that
 * replaces a failed probe's fallback). When the boot probe settles it applies
 * the current cache, so a retry that already answered isn't undone.
 *
 * @param settled - The boot probe.
 * @param setInfo - Receives each server info to render with.
 * @returns A function that stops following.
 */
export function followServerInfo(
  settled: Promise<ServerInfo>,
  setInfo: (info: ServerInfo) => void,
): () => void {
  let following = true;
  const unsubscribe = subscribeServerInfo(setInfo);
  void settled.then((resolved) => {
    if (following) setInfo(getCachedServerInfo() ?? resolved);
  });
  return () => {
    following = false;
    unsubscribe();
  };
}
