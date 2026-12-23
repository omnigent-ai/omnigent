// The pull request metadata catalog's one gate, and its cleanup while the gate is off.

import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { getCachedServerInfo, isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { pullRequestsV2Shown } from "@/lib/workspaceSurfaces";

import { getCurrentUserId } from "@/lib/identity";

import { PullRequestMetadataClient } from "./client";
import { webLocks } from "./leadership";
import { PullRequestMetadataScheduler } from "./scheduler";
import { deletePullRequestMetadataDatabase, pullRequestMetadataNamespace } from "./store";
import { hostMetadataTransport } from "./transport";

let client: PullRequestMetadataClient | null = null;
let scheduler: PullRequestMetadataScheduler | null = null;
let clientUserId: string | null = null;
let deletedWhileOff = false;

/**
 * Whether the catalog is on: the new pull request design shows and `pull_request_metadata_sdk`
 * is on. Read at every use, never cached, so turning it off takes effect at the next one.
 */
export function pullRequestMetadataEnabled(
  serverInfo: ServerInfo | "loading" = getCachedServerInfo() ?? "loading",
): boolean {
  // The flag first: while it's off, nothing else is consulted.
  return (
    isFeatureEnabled(serverInfo, "pull_request_metadata_sdk") && pullRequestsV2Shown(serverInfo)
  );
}

/**
 * The catalog for `userId`, created by the first call that needs it while the gate is on, or
 * null while it's off. Nothing opens, listens or runs a timer before that first call.
 */
export function pullRequestMetadataClient(userId: string | null): PullRequestMetadataClient | null {
  if (!pullRequestMetadataEnabled()) {
    closePullRequestMetadataClient();
    return null;
  }
  if (client && clientUserId === userId) return client;
  closePullRequestMetadataClient();
  clientUserId = userId;
  client = new PullRequestMetadataClient({
    namespace: pullRequestMetadataNamespace(userId),
    enabled: () => pullRequestMetadataEnabled(),
    onDisabled: () => {
      closePullRequestMetadataClient();
      void deletePullRequestMetadataDatabase();
    },
  });
  return client;
}

function closePullRequestMetadataClient(): void {
  scheduler?.close();
  scheduler = null;
  client?.close();
  client = null;
  clientUserId = null;
}

/**
 * The scheduler for `userId`'s catalog, created with it on first use while the gate is on; null
 * while it's off. It sends nothing until a surface asks for a pull request.
 */
export function pullRequestMetadataScheduler(
  userId: string | null,
): PullRequestMetadataScheduler | null {
  const catalog = pullRequestMetadataClient(userId);
  if (!catalog) return null;
  scheduler ??= new PullRequestMetadataScheduler({
    client: catalog,
    transport: hostMetadataTransport,
    enabled: () => pullRequestMetadataEnabled(),
    locks: webLocks(),
  });
  return scheduler;
}

/**
 * A host switched the account it reads `repository` as: the open catalog, if any, forgets
 * what was read there, so a reload doesn't show the old account's answers.
 */
export function forgetPullRequestMetadataRepository(
  githubHost: string,
  repository: string,
  hostId: string | null,
): void {
  client?.forgetRepository(githubHost, repository, hostId);
}

/** How long sign-out waits for the catalog to be revoked before it navigates anyway. */
const REVOKE_TIMEOUT_MS = 1000;

/**
 * Sign-out: delete the signed-in viewer's kept catalog, give its namespace a new generation so
 * no other tab can write it again, and tell those tabs (`revoked`). With the gate off there is
 * nothing to revoke: the database was deleted.
 */
export async function revokePullRequestMetadata(): Promise<void> {
  if (!pullRequestMetadataEnabled()) return;
  const userId = getCurrentUserId();
  if (!pullRequestMetadataNamespace(userId)) return;
  const catalog = client && clientUserId === userId ? client : pullRequestMetadataClient(userId);
  if (!catalog) return;
  const revoke = catalog.ready.then(() => catalog.revoke());
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, REVOKE_TIMEOUT_MS);
  });
  try {
    await Promise.race([revoke.catch(() => {}), timeout]);
  } finally {
    clearTimeout(timer);
    closePullRequestMetadataClient();
  }
}

/**
 * Follow the server's answer: while the gate reads off, drop this tab's catalog and delete the
 * database, once per page load. Each tab's connection closes when another tab deletes it.
 *
 * @deprecated Keep for two releases after the catalog is removed or reverted (0.38.0 at the
 * earliest), so browsers that kept it delete it.
 */
export function followPullRequestMetadataGate(serverInfo: ServerInfo | "loading"): void {
  // A stalled boot's stand-in names no features; only the server's answer decides.
  if (serverInfo === "loading" || isBootFallbackInfo(serverInfo)) return;
  if (pullRequestMetadataEnabled(serverInfo)) {
    deletedWhileOff = false;
    return;
  }
  closePullRequestMetadataClient();
  if (deletedWhileOff) return;
  deletedWhileOff = true;
  void deletePullRequestMetadataDatabase();
}

/** Reset the module's client and its once-per-load cleanup. */
export function resetPullRequestMetadataForTests(): void {
  closePullRequestMetadataClient();
  deletedWhileOff = false;
}
