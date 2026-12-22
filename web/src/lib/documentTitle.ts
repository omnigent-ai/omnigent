import { useEffect, useLayoutEffect } from "react";
import { DEFAULT_APP_NAME, useAppName } from "./branding";
import { useIsEmbedded } from "./embedded";

/** Joins a tab title's parts, e.g. `"Payments" · "Board"`, skipping empty ones. */
export function joinTitle(...parts: (string | null | undefined)[]): string {
  return parts.filter((part) => part?.trim()).join(" · ");
}

/**
 * Titles the browser tab while the calling page is shown, or uses the app name
 * when *title* is empty. Call it once per page, so a page change always replaces
 * the title. Does nothing when the UI is embedded in a host page, which owns it.
 */
export function useDocumentTitle(title: string | null | undefined): void {
  const appName = useAppName().trim() || DEFAULT_APP_NAME;
  const embedded = useIsEmbedded();
  const text = title?.trim() || appName;
  useEffect(() => {
    if (embedded) return;
    document.title = text;
    // A page without its own title shows the app name, not the last page's.
    return () => {
      document.title = appName;
    };
  }, [embedded, text, appName]);
}

/**
 * Titles the tab with the branded app name for pages that set no title of their own.
 * Call it once at the app's root; a page's {@link useDocumentTitle} still wins.
 */
export function useAppNameTitle(appName: string | null | undefined): void {
  const name = appName?.trim();
  // Layout effects run before every passive one, so pages write after this.
  useLayoutEffect(() => {
    if (name) document.title = name;
  }, [name]);
}

/** {@link useDocumentTitle} for a view that's titled only while it's rendered. */
export function DocumentTitle({ title }: { title: string | null | undefined }): null {
  useDocumentTitle(title);
  return null;
}
