// The web page the desktop app shows over this window. Every attach and detach this window asks
// for goes through here, in order. The app applies them in that order and, on its own, only ever
// detaches, so the page on screen is the last one asked for here, or none.

type SetActive = (viewId: string | null, options?: { focus: boolean }) => Promise<unknown>;

/** The page this window last asked the app to show, or null after it asked for none. */
let lastAttached: string | null = null;

function setActive(): SetActive | undefined {
  if (typeof window === "undefined") return undefined;
  return (window as unknown as { omnigentDesktop?: { browserSetActive?: SetActive } })
    .omnigentDesktop?.browserSetActive;
}

/** Show `viewId`'s page over the window, replacing any other; `focus` gives it the keyboard. */
export function attachBrowserView(viewId: string, options?: { focus: boolean }): Promise<unknown> {
  const set = setActive();
  if (!set) return Promise.resolve(undefined);
  lastAttached = viewId;
  return options ? set(viewId, options) : set(viewId);
}

/** Take whichever page shows off the window. The page itself stays open. */
export function detachBrowserViews(): Promise<unknown> {
  const set = setActive();
  if (!set) return Promise.resolve(undefined);
  lastAttached = null;
  return set(null);
}

/** Take `viewId`'s page off the window, if it's the one showing; another page stays. */
export function detachBrowserView(viewId: string): Promise<unknown> {
  if (lastAttached !== viewId) return Promise.resolve(undefined);
  return detachBrowserViews();
}

/** Forget the last request, for tests. */
export function resetBrowserViewAttachmentForTests(): void {
  lastAttached = null;
}
