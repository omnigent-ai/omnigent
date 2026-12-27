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
