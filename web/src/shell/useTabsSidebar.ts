// Whether a session's workspace sidebar shows as tabs, which decides where the app shell
// routes and whether the tabs sidebar's code loads at all.

import { useSyncExternalStore } from "react";

import { useTouchClient } from "@/hooks/useTouchClient";
import { isFeatureEnabled, type ServerInfo } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";

/**
 * The sidebar shows as tabs where the server turns `workspace_sidebar_v2` on, at any window
 * width; a narrow window shows them in a drawer. Touch clients, the mobile apps and phone or
 * tablet browsers, keep the classic drawers.
 */
export function useTabsSidebar(): boolean {
  const serverInfo = useServerInfo();
  const touchClient = useTouchClient();
  return tabsSidebarShown(serverInfo, touchClient);
}

/** {@link useTabsSidebar} outside React, for `serverInfo` on a touch client or not. */
export function tabsSidebarShown(
  serverInfo: ServerInfo | "loading",
  touchClient: boolean,
): boolean {
  return isFeatureEnabled(serverInfo, "workspace_sidebar_v2") && !touchClient;
}

/** A media query reads rem from the browser's font size. */
const WIDE_WINDOW_QUERY = "(min-width: 48rem)";

function subscribeToWidth(callback: () => void): () => void {
  if (typeof window === "undefined" || !window.matchMedia) return () => {};
  const query = window.matchMedia(WIDE_WINDOW_QUERY);
  query.addEventListener("change", callback);
  return () => query.removeEventListener("change", callback);
}

function wideEnough(): boolean {
  if (typeof window === "undefined" || !window.matchMedia) return false;
  return window.matchMedia(WIDE_WINDOW_QUERY).matches;
}

/** The session tool strip and the tabs sidebar share the same minimum width. */
export function useWideWindow(): boolean {
  return useSyncExternalStore(subscribeToWidth, wideEnough, () => false);
}

/**
 * Whether the tabs sidebar's wide-window controls apply now: the tabs sidebar on, in a window
 * 48rem or wider. There the sidebar collapses from its own button, its strip ends with the tab
 * list, and a pane whose shell ends leaves the split.
 */
export function useWideTabsSidebar(): boolean {
  const tabsSidebar = useTabsSidebar();
  const wide = useWideWindow();
  return wide && tabsSidebar;
}
