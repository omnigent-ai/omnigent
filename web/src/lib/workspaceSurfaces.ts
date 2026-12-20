// Which pull request design a device shows. The new page and list (`pull_requests_v2`) show in
// the tabs sidebar (`workspace_sidebar_v2`) only; elsewhere, or with the flag off, the classic
// pull request panel and page show.

import { isTouchClient } from "@/hooks/useTouchClient";
import { isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { tabsSidebarShown, useTabsSidebar } from "@/shell/useTabsSidebar";

/** Whether the new pull request page and list show: the tabs sidebar with `pull_requests_v2`, live. */
export function usePullRequestsV2(): boolean {
  const serverInfo = useServerInfo();
  const tabsSidebar = useTabsSidebar();
  return tabsSidebar && isFeatureEnabled(serverInfo, "pull_requests_v2");
}

/** {@link usePullRequestsV2} outside React: read where it's used, never cached. */
export function pullRequestsV2Shown(serverInfo: ServerInfo | "loading"): boolean {
  return (
    tabsSidebarShown(serverInfo, isTouchClient()) &&
    isFeatureEnabled(serverInfo, "pull_requests_v2")
  );
}
