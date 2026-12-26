import { useEffect } from "react";
import { DEFAULT_APP_NAME, useAppName, useServerName } from "./branding";
import { useIsEmbedded } from "./embedded";
import { formatTabTitle } from "./serverNames";

/** Joins a tab title's parts, e.g. `"Payments" · "Board"`, skipping empty ones. */
export function joinTitle(...parts: (string | null | undefined)[]): string {
  return parts.filter((part) => part?.trim()).join(" · ");
}

/** How many mounted views title the tab through {@link useDocumentTitle}. */
let mountedTitleOwners = 0;

/**
 * Titles the browser tab while the calling page is shown, or uses the app name
 * when *title* is empty. Call it once per page, so a page change always replaces
 * the title. Does nothing when the UI is embedded in a host page, which owns it.
 */
export function useDocumentTitle(title: string | null | undefined): void {
  const serverName = useServerName();
  const appName = formatTabTitle(useTabAppName(), serverName);
  const embedded = useIsEmbedded();
  const text = title?.trim() ? formatTabTitle(title.trim(), serverName) : appName;
  useEffect(() => {
    if (embedded) return;
    document.title = text;
    mountedTitleOwners += 1;
    // A page without its own title shows the app name, not the last page's.
    return () => {
      mountedTitleOwners -= 1;
      document.title = appName;
    };
  }, [embedded, text, appName]);
}

/**
 * Titles the tab with the app name while no page titles it, e.g. an unavailable grid,
 * an error fallback or a loading screen. Call it once at the app's root.
 */
export function useFallbackDocumentTitle(): void {
  const serverName = useServerName();
  const appName = formatTabTitle(useTabAppName(), serverName);
  const embedded = useIsEmbedded();
  // Children's effects run first, so a page that titles the tab is already counted.
  useEffect(() => {
    if (!embedded && mountedTitleOwners === 0) document.title = appName;
  }, [embedded, appName]);
}

/** The app name for tab titles: the branded name, or the default when it's blank. */
export function useTabAppName(): string {
  return useAppName().trim() || DEFAULT_APP_NAME;
}

/** {@link useDocumentTitle} for a view that's titled only while it's rendered. */
export function DocumentTitle({ title }: { title: string | null | undefined }): null {
  useDocumentTitle(title);
  return null;
}
