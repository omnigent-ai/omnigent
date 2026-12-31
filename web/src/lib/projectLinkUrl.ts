import { parseHttpUrl } from "./openLinkInApp";
import { projectFileContentViewerUrl, projectViewerLinkWithoutSliceKey } from "./projectUrl";

/** Stored destinations must be absolute and safe to open without reinterpretation. */
export function safeProjectLinkUrl(destination: string | null | undefined): string | null {
  if (
    !destination ||
    !/^https?:\/\//i.test(destination) ||
    /[\s\\]/.test(destination) ||
    Array.from(destination).some(
      (character) => character.charCodeAt(0) < 32 || character.charCodeAt(0) === 127,
    )
  )
    return null;
  const parsed = parseHttpUrl(destination);
  return parsed && !parsed.username && !parsed.password ? destination : null;
}

/** Display file-content links as app routes without changing their stored destinations. */
export function projectLinkHref(
  destination: string | null | undefined,
  rebasePath?: (path: string) => string,
): string | null {
  const safe = safeProjectLinkUrl(destination);
  return (
    safe &&
    (projectViewerLinkWithoutSliceKey(safe) ??
      projectFileContentViewerUrl(safe, rebasePath)?.href ??
      safe)
  );
}

export function projectLinkName(destination: string | null | undefined, name?: string): string {
  const safe = safeProjectLinkUrl(destination);
  return name?.trim() || (safe ? new URL(safe).hostname.slice(0, 200) : "Link");
}
