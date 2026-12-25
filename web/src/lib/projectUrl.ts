import { getApiBasePath, getBasePath } from "./basePath";
import { SLICE_KEY_PARAM } from "./routingKey";
import { projectNameFromHomePath } from "@/projectHome/projectHomeNavigation";

const PROJECT_FILE_CONTENT = /^\/v1\/projects\/([^/]+)\/files\/[^/]+\/content$/;

/** The project id of a same-origin project-file content URL, or null for any other URL. */
function projectFileProjectId(url: URL): string | null {
  if (url.origin !== window.location.origin) return null;
  for (const base of ["", getBasePath(), getApiBasePath()]) {
    if (!url.pathname.startsWith(base)) continue;
    const match = PROJECT_FILE_CONTENT.exec(url.pathname.slice(base.length));
    if (match) return decodeURIComponent(match[1]);
  }
  return null;
}

function projectFileHref(url: URL, original: string): string {
  return original.startsWith("/") && !original.startsWith("//")
    ? url.pathname + url.search + url.hash
    : url.href;
}

/** Only native downloads and image loads need the routing key in the URL. */
export function withProjectSliceKey(href: string): string {
  if (!href || href.trimStart().startsWith("#")) return href;
  try {
    const url = new URL(href, document.baseURI);
    if (url.searchParams.has(SLICE_KEY_PARAM)) return href;
    const projectId = projectFileProjectId(url);
    if (projectId === null) return href;
    // Keep the existing query encoding intact for saved links and pins.
    url.search += `${url.search ? "&" : "?"}${SLICE_KEY_PARAM}=${encodeURIComponent(projectId)}`;
    return projectFileHref(url, href);
  } catch {
    // Leave malformed URLs and invalid percent escapes alone.
  }
  return href;
}

/** Filter the original query so deleting the key cannot re-encode other parameters. */
export function projectHrefWithoutSliceKey(url: URL, href = url.href): string {
  if (!url.searchParams.has(SLICE_KEY_PARAM)) return href;
  return href.replace(/\?([^#]*)/, (_, query: string) => {
    const remaining = query
      .split("&")
      .filter((part) => !new URLSearchParams(`?${part}`).has(SLICE_KEY_PARAM));
    return remaining.length ? `?${remaining.join("&")}` : "";
  });
}

/** Clean viewer page links while leaving stored destinations and content URLs intact. */
export function projectViewerLinkWithoutSliceKey(href: string): string | null {
  if (!href || href.trimStart().startsWith("#")) return null;
  try {
    const url = new URL(href, document.baseURI);
    if (
      url.origin !== window.location.origin ||
      projectNameFromHomePath(url.pathname) === null ||
      !url.searchParams.has("artifact")
    )
      return null;
    return projectHrefWithoutSliceKey(url, href);
  } catch {
    return null;
  }
}

/**
 * Navigation strips any routing key and preserves the authored path for deployment rebasing.
 * Pins compare canonical URLs and reject another project's key.
 */
export function projectFileLinkWithoutSliceKey(
  href: string,
  usage: "pin" | "navigation" = "pin",
): string | null {
  if (!href || href.trimStart().startsWith("#")) return null;
  try {
    const url = new URL(href, document.baseURI);
    const projectId = projectFileProjectId(url);
    if (projectId === null) return null;
    if (usage === "navigation") return projectHrefWithoutSliceKey(url, href);
    if (url.searchParams.getAll(SLICE_KEY_PARAM).some((key) => key !== projectId)) return null;
    url.searchParams.delete(SLICE_KEY_PARAM);
    return url.href;
  } catch {
    return null;
  }
}
