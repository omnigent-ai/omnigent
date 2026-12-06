// Per-device preference: open chat links in in-app browser tabs on desktop
// instead of the default external browser. Off by default.

const STORAGE_KEY = "omnigent:open-links-in-app";

export function readOpenLinksInApp(): boolean {
  try {
    return window.localStorage.getItem(STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

export function writeOpenLinksInApp(value: boolean): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, String(value));
  } catch {
    // localStorage quota or access errors shouldn't break the app.
  }
}

const PULL_REQUEST_LINKS_KEY = "omnigent:open-pull-request-links-in-sidebar";

/** Whether a plain click on a chat's PR link shows it in the chat's sidebar; on unless turned off. */
export function readOpenPullRequestLinksInSidebar(): boolean {
  try {
    return window.localStorage.getItem(PULL_REQUEST_LINKS_KEY) !== "false";
  } catch {
    return true;
  }
}

export function writeOpenPullRequestLinksInSidebar(value: boolean): void {
  try {
    window.localStorage.setItem(PULL_REQUEST_LINKS_KEY, String(value));
  } catch {
    // localStorage quota or access errors shouldn't break the app.
  }
}
