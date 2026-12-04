// Space code opens pages by URL. Inside the app they open in place, through the app's router,
// so the shell (and a live session) stays mounted.
import { useCallback } from "react";

import { withBasePath } from "@/lib/basePath";
import { getOmnigentTransformShareLink } from "@/lib/host";
import { useNavigate } from "@/lib/routing";
import { spaceBoardPath } from "@/spaces/host/spacePages";
import type { SpaceNavigate } from "@/spaces/host/spaceSession";
import type { SpaceOpenEntry } from "@/spaces/host/spaceTelemetry";

/** Link state saying whether opening a space full screen leaves the sidebar as it is. */
export interface SpaceOpenState {
  keepSidebar?: boolean;
  /** Where the open came from, for timing; the page's own link when none is given. */
  entry?: SpaceOpenEntry;
}

/**
 * The state for every link or navigation inside Omnigent that opens a space's page: the sidebar
 * stays as it is. A host's router can give in-app entries the key of a fresh load, so the key
 * alone can't tell them apart.
 */
export const IN_APP_SPACE_OPEN: SpaceOpenState = { keepSidebar: true };

/** The state for an in-app open of a space from `entry`, which keeps the sidebar as it is. */
export function inAppSpaceOpen(entry: SpaceOpenEntry): SpaceOpenState {
  return { keepSidebar: true, entry };
}

/** Where a space was opened from: the link's entry, else from the sidebar or a fresh link. */
export function spaceOpenEntry(location: { key: string; state: unknown }): SpaceOpenEntry {
  const entry = (location.state as SpaceOpenState | null)?.entry;
  if (entry !== undefined) return entry;
  return spaceOpenKeepsSidebar(location) ? "sidebar" : "link";
}

/**
 * Whether a space opened full screen leaves the sidebar as it is: yes when the viewer opened it
 * from inside Omnigent, no for a link opened in a new tab or pasted into the address bar, which
 * opens it with the sidebar closed. Link state that says so wins.
 */
export function spaceOpenKeepsSidebar(location: { key: string; state: unknown }): boolean {
  const kept = (location.state as SpaceOpenState | null)?.keepSidebar;
  if (typeof kept === "boolean") return kept;
  // The router names the entry the browser loaded "default"; each navigation in the app gets
  // its own key, which the browser keeps across a reload.
  return location.key !== "default";
}

/** The app path of a same-origin URL, or the path itself. */
export function appPathFromUrl(url: string): string {
  if (url.startsWith("/")) return url;
  const parsed = new URL(url, window.location.origin);
  return `${parsed.pathname}${parsed.search}${parsed.hash}`;
}

const SPACE_PAGE_PATH = /^\/space\/[^/?#]+\/?(?:[?#]|$)/;

/** Opens a URL from space code in this tab, replacing the current entry with `replace`. */
export function useSpaceNavigate({ replace = false }: { replace?: boolean } = {}): SpaceNavigate {
  const navigate = useNavigate();
  return useCallback(
    (url: string) => {
      const path = appPathFromUrl(url);
      navigate(path, {
        replace,
        ...(SPACE_PAGE_PATH.test(path) ? { state: IN_APP_SPACE_OPEN } : {}),
      });
    },
    [navigate, replace],
  );
}

/** What went wrong, in the server's words when it said. */
export function spaceErrorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  return typeof error === "string" && error ? error : "Something went wrong.";
}

/**
 * The absolute URL that opens a space, like a session's share link: through the host's link
 * transform in the embed, else this page's origin and base path.
 */
/** A template's link, which opens "Use this template" for the people it is shared with. */
export function spaceTemplateLink(
  templateId: string,
  rebasePath: (path: string) => string,
): string {
  const path = rebasePath(`/space/template/${encodeURIComponent(templateId)}`);
  const transform = getOmnigentTransformShareLink();
  return transform ? transform(path) : `${window.location.origin}${withBasePath(path)}`;
}

export function spaceLink(spaceId: string, rebasePath: (path: string) => string): string {
  const path = rebasePath(spaceBoardPath(spaceId));
  const transform = getOmnigentTransformShareLink();
  return transform ? transform(path) : `${window.location.origin}${withBasePath(path)}`;
}
