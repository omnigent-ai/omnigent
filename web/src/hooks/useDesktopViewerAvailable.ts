import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCurrentUserId } from "@/lib/identity";

import { type Host, useHosts } from "./useHosts";

// The single-user local server's owner of every host.
const LOCAL_OWNER = "local";

/** Whether the signed-in user owns *host*; the desktop shows every session's work. */
export function hostOwnedByCurrentUser(
  host: Pick<Host, "owner">,
  userId: string | null = getCurrentUserId(),
): boolean {
  if (host.owner === LOCAL_OWNER) return userId === null || userId === LOCAL_OWNER;
  return userId !== null && host.owner === userId;
}

/**
 * Whether a session on *hostId* offers the Desktop view: `desktop_viewer` is on, the
 * host reports `desktop_viewer_supported`, and the signed-in user owns it. Lists no
 * hosts while the feature is off.
 */
export function useDesktopViewerAvailable(hostId: string | null | undefined): boolean {
  const info = useServerInfo();
  const enabled = Boolean(hostId) && isFeatureEnabled(info, "desktop_viewer");
  const { data: hosts } = useHosts({ enabled, includeSandbox: true });
  if (!enabled || !hosts) return false;
  const host = hosts.find((candidate) => candidate.host_id === hostId);
  return host?.desktop_viewer_supported === true && hostOwnedByCurrentUser(host);
}
