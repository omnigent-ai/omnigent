// What the UI flag picker says beside a feature an override can't fully turn on here.

import { type FeatureKey, isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { workspaceRoutesFor } from "@/lib/workspaceRoutes";

/** Why `feature` won't show on this server whatever its override, or nothing when it can. */
export function uiFeatureNote(info: ServerInfo, feature: FeatureKey): string | undefined {
  if (feature !== "pull_requests_v2") return undefined;
  // The new page shows in the tabs sidebar only, and reads through a workspace route.
  if (!isFeatureEnabled(info, "workspace_sidebar_v2")) {
    return "The new page won't show without Workspace sidebar v2.";
  }
  if (isFeatureEnabled(info, "spaces")) {
    return "The new page won't show while this server has Spaces on.";
  }
  if (workspaceRoutesFor(info).length === 0) {
    return "The new page won't show: this server has the workspace API off.";
  }
  return undefined;
}
