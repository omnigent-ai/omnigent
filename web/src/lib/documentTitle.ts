import { useEffect } from "react";
import { useAppName } from "./branding";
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
  const appName = useAppName();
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

/** {@link useDocumentTitle} for a view that's titled only while it's rendered. */
export function DocumentTitle({ title }: { title: string | null | undefined }): null {
  useDocumentTitle(title);
  return null;
}
