import { withBasePath } from "@/lib/basePath";
import { getOmnigentTransformShareLink } from "@/lib/host";
import { ticketNumberPath } from "@/lib/projectTicketsApi";
import { projectHomePath } from "@/projectHome/projectHomeNavigation";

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
  if (!params) return link;

  let url: URL;
  try {
    url = new URL(link, window.location.origin);
  } catch {
    url = new URL(fallbackLink);
  }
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
 * The absolute URL of a project's home, resolved like `getShareableSessionLink`
 * so embedded hosts and base-path deployments get a link others can open.
 */
export function getShareableProjectLink(
  projectRef: string,
  rebasePath: (path: string) => string,
): string {
  return getShareableAppLink(projectHomePath(projectRef), rebasePath);
}

/** The absolute URL that opens a ticket in a project's board, with the ticket selected. */
export function getShareableTicketLink(
  projectRef: string,
  ticketId: string,
  rebasePath: (path: string) => string,
): string {
  return getShareableAppLink(
    projectHomePath(projectRef),
    rebasePath,
    new URLSearchParams({ ticket: ticketId }),
  );
}

/** The absolute short URL that opens ticket *number*'s page, such as `…/tickets/T-412`. */
export function getShareableTicketNumberLink(
  number: number,
  rebasePath: (path: string) => string,
): string {
  return getShareableAppLink(ticketNumberPath(number), rebasePath);
}
