// The Sourcegraph instance the file viewer's "Open in Sourcegraph" links to. Set from
// Settings → Git; remembered per browser and kept in sync across windows. Unset hides
// the item, since a public instance can't open a private repository.

import { useSyncExternalStore } from "react";

export const SOURCEGRAPH_URL_STORAGE_KEY = "omnigent:sourcegraph-url";
const CHANGE_EVENT = "omnigent:sourcegraph-url-changed";

/**
 * The instance's base URL, such as `https://sourcegraph.example.com`, without a trailing
 * slash; null for a blank value or anything but a plain http(s) URL.
 */
export function normalizeSourcegraphUrl(value: string | null | undefined): string | null {
  const trimmed = value?.trim() ?? "";
  if (trimmed === "") return null;
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
  if (parsed.username || parsed.password || parsed.search || parsed.hash) return null;
  return `${parsed.origin}${parsed.pathname.replace(/\/+$/, "")}`;
}

/** The text saved in Settings, trimmed; "" when nothing is saved or storage is unreadable. */
export function readSourcegraphUrlSetting(): string {
  try {
    return localStorage.getItem(SOURCEGRAPH_URL_STORAGE_KEY)?.trim() ?? "";
  } catch {
    return "";
  }
}

/** Saves `value` as typed; a blank value clears the setting, which hides the item. */
export function writeSourcegraphUrlSetting(value: string): void {
  try {
    if (value.trim() === "") localStorage.removeItem(SOURCEGRAPH_URL_STORAGE_KEY);
    else localStorage.setItem(SOURCEGRAPH_URL_STORAGE_KEY, value);
  } catch {
    // A browser that can't save preferences keeps the item hidden.
  }
  notifySourcegraphUrlChanged();
}

/** Tells this window's readers about a same-tab write, such as a settings import. */
export function notifySourcegraphUrlChanged(): void {
  window.dispatchEvent(new Event(CHANGE_EVENT));
}

function subscribe(listener: () => void) {
  window.addEventListener(CHANGE_EVENT, listener);
  window.addEventListener("storage", listener);
  return () => {
    window.removeEventListener(CHANGE_EVENT, listener);
    window.removeEventListener("storage", listener);
  };
}

/** The configured instance's base URL, or null while none is set or the saved text isn't one. */
export function useSourcegraphUrl(): string | null {
  const saved = useSyncExternalStore(subscribe, readSourcegraphUrlSetting, () => "");
  return normalizeSourcegraphUrl(saved);
}
