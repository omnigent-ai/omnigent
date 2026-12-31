import { parseHttpUrl } from "./openLinkInApp";
import {
  projectFileContentViewerUrl,
  projectFileLinkWithoutSliceKey,
  projectViewerLinkWithoutSliceKey,
} from "./projectUrl";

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

/** Keep legacy routing keys out of displayed links without changing stored destinations. */
export function projectLinkHref(destination: string | null | undefined): string | null {
  const safe = safeProjectLinkUrl(destination);
  return (
    safe &&
    (projectViewerLinkWithoutSliceKey(safe) ??
      projectFileLinkWithoutSliceKey(safe, "navigation") ??
      safe)
  );
}

export function projectLinkName(destination: string | null | undefined, name?: string): string {
  const safe = safeProjectLinkUrl(destination);
  return name?.trim() || (safe ? new URL(safe).hostname.slice(0, 200) : "Link");
}

/** Keep the authored href available while plain clicks use authenticated viewer reads. */
export function openProjectLinkViewer(
  event: Pick<
    MouseEvent,
    "defaultPrevented" | "button" | "ctrlKey" | "metaKey" | "shiftKey" | "altKey" | "preventDefault"
  >,
  href: string,
  rebasePath: (path: string) => string,
): void {
  if (
    event.defaultPrevented ||
    event.button !== 0 ||
    event.ctrlKey ||
    event.metaKey ||
    event.shiftKey ||
    event.altKey
  )
    return;
  const viewer = projectFileContentViewerUrl(href, rebasePath);
  if (!viewer) return;
  event.preventDefault();
  window.open(viewer.href, "_blank", "noopener,noreferrer");
}
