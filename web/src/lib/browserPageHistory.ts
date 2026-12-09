// Where each browser view's page can step in its own history, as its pane last heard from
// the shell. The tabs sidebar's Back and Forward read it to step a page before the workspace.

import { useSyncExternalStore } from "react";

import { type BrowserPageNavState, stepBrowserPage } from "@/lib/nativeBridge";

const pages = new Map<string, BrowserPageNavState>();
const listeners = new Set<() => void>();

function notify(): void {
  for (const listener of [...listeners]) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/** Record what the shell reported for `viewId`'s page. */
export function publishBrowserPageHistory(viewId: string, state: BrowserPageNavState): void {
  const known = pages.get(viewId);
  if (known?.canGoBack === state.canGoBack && known.canGoForward === state.canGoForward) return;
  pages.set(viewId, { canGoBack: state.canGoBack, canGoForward: state.canGoForward });
  notify();
}

/** Forget `viewId`'s page, as when its view closes: nothing is known about it then. */
export function forgetBrowserPageHistory(viewId: string): void {
  if (pages.delete(viewId)) notify();
}

/** What's known about `viewId`'s page history; undefined until the shell reports it. */
export function readBrowserPageHistory(viewId: string): BrowserPageNavState | undefined {
  return pages.get(viewId);
}

/** `viewId`'s page history, kept current; undefined for null or an unreported view. */
export function useBrowserPageHistory(viewId: string | null): BrowserPageNavState | undefined {
  return useSyncExternalStore(subscribe, () =>
    viewId === null ? undefined : readBrowserPageHistory(viewId),
  );
}

/** Step `viewId`'s page and record where it can step next; false when it didn't go. */
export async function stepBrowserPageHistory(
  viewId: string,
  direction: "back" | "forward",
): Promise<boolean> {
  const result = await stepBrowserPage(viewId, direction);
  if (result && typeof result.canGoBack === "boolean" && typeof result.canGoForward === "boolean") {
    publishBrowserPageHistory(viewId, {
      canGoBack: result.canGoBack,
      canGoForward: result.canGoForward,
    });
  }
  return result?.ok === true;
}

/** Drop every view's record, between tests. */
export function resetBrowserPageHistoryForTests(): void {
  pages.clear();
  notify();
}
