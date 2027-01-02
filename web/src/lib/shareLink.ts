import { withBasePath } from "@/lib/basePath";
import { getOmnigentTransformShareLink } from "@/lib/host";

function fileShareParams(filePath: string): URLSearchParams {
  return new URLSearchParams({ file: filePath, fullscreen: "1" });
}

export function getSessionSharePath(sessionId: string, filePath?: string): string {
  const path = `/c/${sessionId}`;
  return filePath ? `${path}?${fileShareParams(filePath)}` : path;
}

/**
 * The absolute URL people outside Omnigent use to open an app *path*, with *params* in
 * its query.
 *
 * The basename-rebased path goes through the host's `transformShareLink` in the embed,
 * which returns the full URL (its own origin, routing, and query). Standalone has no
 * transform, so the deployment base path (e.g. `/proxy/6767`) and the page's origin
 * are added here.
 *
 * @param path - An app path, e.g. `"/projects/web"`.
 * @param rebasePath - The active `useRebasePath()` primitive.
 * @param params - Query parameters to set on the app route, even under hash routing.
 */
export function getShareableAppLink(
  path: string,
  rebasePath: (path: string) => string,
  params?: URLSearchParams,
): string {
  const rebased = rebasePath(path);
  const transform = getOmnigentTransformShareLink();
  const fallbackLink = `${window.location.origin}${withBasePath(rebased)}`;
  const link = transform ? transform(rebased) : fallbackLink;

  // Always resolve the link, so a host transform's relative result still becomes absolute.
  let url: URL;
  try {
    url = new URL(link, window.location.origin);
  } catch {
    url = new URL(fallbackLink);
  }
  if (!params) return url.toString();
  const target = url.hash.startsWith("#/") ? new URL(url.hash.slice(1), url.origin) : url;
  for (const [key, value] of params) target.searchParams.set(key, value);
  if (target !== url) url.hash = `${target.pathname}${target.search}${target.hash}`;
  return url.toString();
}

/**
 * The absolute URL people outside Omnigent use to open a session.
 *
 * @param sessionId - The session to link, e.g. `"conv_123"`.
 * @param rebasePath - The active `useRebasePath()` primitive.
 * @param filePath - Optional workspace file to open in full screen.
 */
export function getShareableSessionLink(
  sessionId: string,
  rebasePath: (path: string) => string,
  filePath?: string,
): string {
  return getShareableAppLink(
    getSessionSharePath(sessionId),
    rebasePath,
    filePath ? fileShareParams(filePath) : undefined,
  );
}

/**
 * The app path of the page *href* opens when it is *ownLink* for the ID *segment* captures from
 * its fragment (a host that routes by hash) or path, else null: other servers' links stay links.
 */
export function sameServerAppPath(
  href: string,
  segment: RegExp,
  ownLink: (id: string) => string,
  appPath: (id: string) => string,
): string | null {
  try {
    const link = new URL(href, window.location.href);
    if (link.protocol !== "http:" && link.protocol !== "https:") return null;
    const match = segment.exec(link.hash)?.[1] ?? segment.exec(link.pathname)?.[1];
    if (!match) return null;
    const id = decodeURIComponent(match);
    const own = new URL(ownLink(id), window.location.href);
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
    return appPath(id);
  } catch {
    return null;
  }
}

const SESSION_LINK_SEGMENT = /\/c\/([A-Za-z0-9_-]+)\/?(?:[?#]|$)/;

/** The app path of the chat *href* opens when it is this server's session link, else null. */
export function sameServerSessionLinkPath(
  href: string,
  rebasePath: (path: string) => string,
): string | null {
  return sameServerAppPath(
    href,
    SESSION_LINK_SEGMENT,
    (sessionId) => getShareableSessionLink(sessionId, rebasePath),
    (sessionId) => getSessionSharePath(sessionId),
  );
}
