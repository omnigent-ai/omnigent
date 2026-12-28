// Per-device preference: where omnigent opens a page for the user. Without the Chrome browser
// it is the "Open links in the in-app browser" switch, stored as "true" or "false"; with it,
// one Default browser choice kept under the same key, which also takes "chrome".

const STORAGE_KEY = "omnigent:open-links-in-app";
const CHROME_VALUE = "chrome";

/** Where links and the workspace's new browser tab open. */
export type DefaultBrowser = "system" | "in-app" | "chrome";

function readStored(): string | null {
  try {
    return window.localStorage.getItem(STORAGE_KEY);
  } catch {
    return null;
  }
}

function writeStored(value: string): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, value);
  } catch {
    // localStorage quota or access errors shouldn't break the app.
  }
}

/** The stored choice; the switch's "true" reads as in-app and anything else as system. */
export function readDefaultBrowser(): DefaultBrowser {
  const stored = readStored();
  if (stored === CHROME_VALUE) return "chrome";
  return stored === "true" ? "in-app" : "system";
}

export function writeDefaultBrowser(value: DefaultBrowser): void {
  if (value === "chrome") writeStored(CHROME_VALUE);
  else writeStored(String(value === "in-app"));
}

/** The switch's state: on for in-app, and for Chrome browser, which falls back to in-app. */
export function readOpenLinksInApp(): boolean {
  return readDefaultBrowser() !== "system";
}

export function writeOpenLinksInApp(value: boolean): void {
  writeStored(String(value));
}
