import { getApiBasePath, getBasePath } from "./basePath";
import { SLICE_KEY_PARAM } from "./routingKey";

/** Browser navigations and images cannot send the project's routing header. */
export function withProjectSliceKey(href: string): string {
  if (!href || href.trimStart().startsWith("#")) return href;
  try {
    const url = new URL(href, document.baseURI);
    if (url.origin !== window.location.origin || url.searchParams.has(SLICE_KEY_PARAM)) return href;

    for (const base of ["", getBasePath(), getApiBasePath()]) {
      if (!url.pathname.startsWith(base)) continue;
      const path = url.pathname.slice(base.length);
      const match = /^\/v1\/projects\/([^/]+)\/files\/[^/]+\/content$/.exec(path);
      if (!match) continue;
      const projectId = decodeURIComponent(match[1]);
      // Keep the existing query encoding intact for saved links and pins.
      url.search += `${url.search ? "&" : "?"}${SLICE_KEY_PARAM}=${encodeURIComponent(projectId)}`;
      return href.startsWith("/") && !href.startsWith("//")
        ? url.pathname + url.search + url.hash
        : url.href;
    }
  } catch {
    // Leave malformed URLs and invalid percent escapes alone.
  }
  return href;
}
