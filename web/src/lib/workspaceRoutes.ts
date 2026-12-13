// Which routes reach a session's workspace API, from the server's flags and the desktop shell.
// Kept apart from the API client so a screen can ask without loading the client.

import { isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { workspaceSocketBridge } from "@/lib/nativeBridge";

export type Route = "direct" | "server";

/** The routes `info`'s flags and this shell turn on, most direct first. */
export function workspaceRoutesFor(info: ServerInfo | "loading"): Route[] {
  const routes: Route[] = [];
  if (workspaceSocketBridge() && isFeatureEnabled(info, "workspace_direct_access")) {
    routes.push("direct");
  }
  if (isFeatureEnabled(info, "workspace_api_server_access")) routes.push("server");
  return routes;
}
