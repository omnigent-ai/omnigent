// The pull request metadata catalog's one gate, and its cleanup while the gate is off.

import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { getCachedServerInfo, isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { pullRequestsV2Shown } from "@/lib/workspaceSurfaces";

import { PullRequestMetadataClient } from "./client";
import { deletePullRequestMetadataDatabase, pullRequestMetadataNamespace } from "./store";

let client: PullRequestMetadataClient | null = null;
let clientUserId: string | null = null;
let deletedWhileOff = false;

/**
 * Whether the catalog is on: the new pull request design shows and `pull_request_metadata_sdk`
 * is on. Read at every use, never cached, so turning it off takes effect at the next one.
 */
export function pullRequestMetadataEnabled(
  serverInfo: ServerInfo | "loading" = getCachedServerInfo() ?? "loading",
): boolean {
  return (
    pullRequestsV2Shown(serverInfo) && isFeatureEnabled(serverInfo, "pull_request_metadata_sdk")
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
  client?.close();
  client = null;
  clientUserId = null;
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
