// The Sourcegraph instance the file viewer's "Open in Sourcegraph" links to. Set from
// Settings → Git; remembered per browser and kept in sync across windows. Unset hides
// the item, since a public instance can't open a private repository.

import { createStoredPreference } from "./storedChoicePreference";

export const SOURCEGRAPH_URL_STORAGE_KEY = "omnigent:sourcegraph-url";

// The text as typed, so Settings can show what it can't use; "" when unset.
const sourcegraphUrlPreference = createStoredPreference<string>(
  SOURCEGRAPH_URL_STORAGE_KEY,
  (stored) => stored.trim(),
  "",
);

/** The instance's base URL without a trailing slash; null unless a plain http(s) URL. */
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
export const readSourcegraphUrlSetting = sourcegraphUrlPreference.read;

/** Saves `value` as typed; a blank value clears the setting, which hides the item. */
export function writeSourcegraphUrlSetting(value: string): void {
  sourcegraphUrlPreference.write(value.trim() === "" ? "" : value);
}

/** Tells this window's readers about a same-tab write, such as a settings import. */
export const notifySourcegraphUrlChanged = sourcegraphUrlPreference.notifyChanged;

/** The configured instance's base URL, or null while none is set or the saved text isn't one. */
export function useSourcegraphUrl(): string | null {
  return normalizeSourcegraphUrl(sourcegraphUrlPreference.use());
}
