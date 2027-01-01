// Space code opens pages by URL. Inside the app they open in place, through the app's router,
// so the shell (and a live session) stays mounted.
import { useCallback, useLayoutEffect } from "react";

import { withBasePath } from "@/lib/basePath";
import { getOmnigentTransformShareLink } from "@/lib/host";
import { useNavigate } from "@/lib/routing";
import { spaceBoardPath } from "@/spaces/host/spacePages";
import type { SpaceNavigate } from "@/spaces/host/spaceSession";

/** Link state marking a space page opened from inside Omnigent. */
export interface SpaceOpenState {
  inApp?: boolean;
}

/**
 * The state for every link or navigation inside Omnigent that opens a space's page. A host's
 * router can give in-app entries the key of a fresh load, so the key alone can't tell them apart.
 */
export const IN_APP_SPACE_OPEN: SpaceOpenState = { inApp: true };

// The app can remount within one document, so remember its first committed path across mounts.
let firstAppPath: string | null = null;
let appMoved = false;
const navigationListeners = new Set<(pathname: string, search: string) => void>();

/** Watches committed router locations, including those from an embedding host. */
export function onSpaceNavigation(
  listener: (pathname: string, search: string) => void,
): () => void {
  navigationListeners.add(listener);
  return () => navigationListeners.delete(listener);
}

/** Records committed paths, before a space page's passive effects classify its open. */
export function useSpaceNavigationTracker(pathname: string, search = ""): void {
  useLayoutEffect(() => {
    const path = pathname.replace(/\/+$/, "") || "/";
    if (firstAppPath === null) firstAppPath = path;
    else if (path !== firstAppPath) appMoved = true;
    for (const listener of navigationListeners) listener(path, search);
  }, [pathname, search]);
}

export function resetSpaceNavigationTrackerForTests(): void {
  firstAppPath = null;
  appMoved = false;
}

/**
 * Whether a space page was opened from inside Omnigent, rather than as a link opened in a new tab
 * or pasted into the address bar. Link state that says so wins.
 */
export function spaceOpenIsInApp(location: { key: string; state: unknown }): boolean {
  const inApp = (location.state as SpaceOpenState | null)?.inApp;
  if (typeof inApp === "boolean") return inApp;
  // A host may discard both state and key. A committed path change still identifies an
  // in-app open, including when the app shell remounts without a document reload.
  return location.key !== "default" || appMoved;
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

// A space page's segment in a link's fragment, for a host that routes by hash, or in its path.
const SPACE_LINK_SEGMENT = /\/space\/([^/?#]+)\/?(?:[?#]|$)/;

// The app path of the space page `href` opens when `spaceLink` wrote it for this server, else
// null: a link to a space on another server or workspace stays a link.
export function sameServerSpacePath(
  href: string,
  rebasePath: (path: string) => string,
): string | null {
  try {
    const link = new URL(href, window.location.href);
    if (link.protocol !== "http:" && link.protocol !== "https:") return null;
    const segment =
      SPACE_LINK_SEGMENT.exec(link.hash)?.[1] ?? SPACE_LINK_SEGMENT.exec(link.pathname)?.[1];
    if (!segment) return null;
    const spaceId = decodeURIComponent(segment);
    const own = new URL(spaceLink(spaceId, rebasePath), window.location.href);
    const trim = (part: string) => part.replace(/\/+$/, "");
    const query = (url: URL) => {
      const params = new URLSearchParams(url.search);
      params.sort();
      return params.toString();
    };
    if (
      link.origin !== own.origin ||
      trim(link.pathname) !== trim(own.pathname) ||
      trim(link.hash) !== trim(own.hash) ||
      query(link) !== query(own)
    ) {
      return null;
    }
    return spaceBoardPath(spaceId);
  } catch {
    return null;
  }
}
