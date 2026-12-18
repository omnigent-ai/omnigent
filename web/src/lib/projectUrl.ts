import { getApiBasePath, getBasePath } from "./basePath";
import { SLICE_KEY_PARAM } from "./routingKey";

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

/** Browser navigations and images cannot send the project's routing header. */
export function withProjectSliceKey(href: string): string {
  if (!href || href.trimStart().startsWith("#")) return href;
  try {
    const url = new URL(href, document.baseURI);
    if (url.searchParams.has(SLICE_KEY_PARAM)) return href;
    const projectId = projectFileProjectId(url);
    if (projectId === null) return href;
    // Keep the existing query encoding intact for saved links and pins.
    url.search += `${url.search ? "&" : "?"}${SLICE_KEY_PARAM}=${encodeURIComponent(projectId)}`;
    return href.startsWith("/") && !href.startsWith("//")
      ? url.pathname + url.search + url.hash
      : url.href;
  } catch {
    // Leave malformed URLs and invalid percent escapes alone.
  }
  return href;
}

/**
 * A project-file link without its own project's routing key, wherever the key sits, so
 * keyed and unkeyed forms compare equal. Null for other links or for another project's key.
 */
export function projectFileLinkWithoutSliceKey(href: string): string | null {
  if (!href || href.trimStart().startsWith("#")) return null;
  try {
    const url = new URL(href, document.baseURI);
    const projectId = projectFileProjectId(url);
    if (projectId === null) return null;
    if (url.searchParams.getAll(SLICE_KEY_PARAM).some((key) => key !== projectId)) return null;
    url.searchParams.delete(SLICE_KEY_PARAM);
    return url.href;
  } catch {
    return null;
  }
}
