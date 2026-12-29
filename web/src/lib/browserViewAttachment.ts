// The web page the desktop app shows over this window. Every attach and detach this window asks
// for goes through here, in order. The app applies them in that order and, on its own, only ever
// detaches, so the page on screen is the last one asked for here, or none.

type SetActive = (viewId: string | null, options?: { focus: boolean }) => Promise<unknown>;

/** The pages on screen that want the window, the one asked for last at the end. */
const wanting: string[] = [];
/** The page this window last asked the app to show, or null after it asked for none. */
let lastAttached: string | null = null;

function setActive(): SetActive | undefined {
  if (typeof window === "undefined") return undefined;
  return (window as unknown as { omnigentDesktop?: { browserSetActive?: SetActive } })
    .omnigentDesktop?.browserSetActive;
}

function send(viewId: string | null, options?: { focus: boolean }): Promise<unknown> {
  const set = setActive();
  if (!set) return Promise.resolve(undefined);
  lastAttached = viewId;
  if (viewId === null) return set(null);
  return options ? set(viewId, options) : set(viewId);
}

function forget(viewId: string): void {
  const index = wanting.indexOf(viewId);
  if (index !== -1) wanting.splice(index, 1);
}

/** Show `viewId`'s page over the window, replacing any other; `focus` gives it the keyboard. */
export function attachBrowserView(viewId: string, options?: { focus: boolean }): Promise<unknown> {
  forget(viewId);
  wanting.push(viewId);
  return send(viewId, options);
}

/** Take whichever page shows off the window for now; the pages stay open and still want it. */
export function detachBrowserViews(): Promise<unknown> {
  return send(null);
}

/**
 * `viewId`'s page no longer wants the window. If it's the one showing, the newest page that still
 * does takes it back, else none. That waits for the rest of the change, as when switching
 * sessions takes every page off at once.
 */
export function detachBrowserView(viewId: string): Promise<unknown> {
  forget(viewId);
  if (lastAttached !== viewId) return Promise.resolve(undefined);
  return Promise.resolve().then(() => {
    // Another request since, or a page still wanting the window, already decided what shows.
    if (lastAttached === null || wanting.includes(lastAttached)) return undefined;
    return send(wanting.at(-1) ?? null);
  });
}

/** Forget every page, for tests. */
export function resetBrowserViewAttachmentForTests(): void {
  wanting.length = 0;
  lastAttached = null;
}
