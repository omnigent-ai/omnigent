// A copy of the viewer's own session list in localStorage, per server and viewer,
// shown after a reload only while `GET /v1/sessions` fails. A normal load never
// reads it.

import { hashKey, type QueryClient, type QueryKey } from "@tanstack/react-query";
import type { Conversation, SessionSortBy } from "@/hooks/useConversations";
import { durableServerScope } from "./durableServerScope";
import { getOmnigentPersistSessionList } from "./host";
import type { ConversationsInfiniteData } from "./sessionListCache";
import { compareSessionRows } from "./sidebarData";

const STORAGE_PREFIX = "omnigent:session-list:v1:";
const SAVED_SESSION_LIST_VERSION = 1;
// Changed by every sign-out on this origin. A page saves only while it still
// holds the value it read when it loaded, so no open page can restore a list.
const SIGN_OUT_GENERATION_KEY = "omnigent:session-list:sign-out";

/**
 * Dispatched on `window` to forget saved lists. The desktop shell sends it to a
 * server's pages before it signs that server out (see `signOutOfServer` there).
 */
export const SERVER_SIGN_OUT_EVENT = "omnigent:server-sign-out";

/** A saved list older than this is too stale to stand in for the real one. */
export const SAVED_SESSION_LIST_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000;
/** Rows kept per saved list, first in the list's order. */
export const SAVED_SESSION_LIST_MAX_ROWS = 100;
/** Streamed updates can change the list many times a second; save at most this often. */
export const SAVED_SESSION_LIST_WRITE_DELAY_MS = 500;

interface SavedSessionList {
  version: typeof SAVED_SESSION_LIST_VERSION;
  /** Epoch milliseconds. */
  savedAt: number;
  rows: Conversation[];
}

function readSignOutGeneration(): string | null {
  try {
    return window.localStorage.getItem(SIGN_OUT_GENERATION_KEY);
  } catch {
    return null;
  }
}

let pageGeneration = typeof window === "undefined" ? null : readSignOutGeneration();
let savingStopped = false;
// Keys this page wrote, removed again if another page signs out.
const writtenKeys = new Set<string>();

function savingAllowed(): boolean {
  if (!savingStopped && readSignOutGeneration() !== pageGeneration) savingStopped = true;
  return !savingStopped;
}

/**
 * The storage key for `userId`'s list on this server, or null when the server
 * or the viewer is unknown, or the host turned saving off.
 */
export function savedSessionListKey(userId: string | null): string | null {
  if (!getOmnigentPersistSessionList()) return null;
  const server = durableServerScope();
  if (!server || !userId) return null;
  return `${STORAGE_PREFIX}${JSON.stringify([server, userId])}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

// Streamed updates turn nullable fields to undefined, so those may be absent.
function isSavedRow(value: unknown): value is Conversation {
  if (!isRecord(value)) return false;
  const { id, object, title, created_at, updated_at, labels, permission_level } = value;
  return (
    typeof id === "string" &&
    object === "conversation" &&
    (title == null || typeof title === "string") &&
    typeof created_at === "number" &&
    typeof updated_at === "number" &&
    isRecord(labels) &&
    Object.values(labels).every((label) => typeof label === "string") &&
    (permission_level == null || typeof permission_level === "number")
  );
}

function isSavedSessionList(value: unknown): value is SavedSessionList {
  return (
    isRecord(value) &&
    value.version === SAVED_SESSION_LIST_VERSION &&
    typeof value.savedAt === "number" &&
    Array.isArray(value.rows) &&
    value.rows.every(isSavedRow)
  );
}

function removeEntry(key: string): void {
  try {
    window.localStorage.removeItem(key);
  } catch {
    // Storage is unavailable; there is nothing to remove.
  }
}

function savedListKeys(): string[] {
  const keys: string[] = [];
  try {
    for (let index = 0; index < window.localStorage.length; index++) {
      const key = window.localStorage.key(index);
      if (key?.startsWith(STORAGE_PREFIX)) keys.push(key);
    }
  } catch {
    // Storage is unavailable.
  }
  return keys;
}

function serverOfKey(key: string): string | null {
  try {
    const scope: unknown = JSON.parse(key.slice(STORAGE_PREFIX.length));
    return Array.isArray(scope) && typeof scope[0] === "string" ? scope[0] : null;
  } catch {
    return null;
  }
}

/**
 * `userId`'s saved rows on this server, or null when there are none, they are
 * expired, or they can't be read. An expired or malformed entry is removed.
 */
export function readSavedSessionList(
  userId: string | null,
  now: number = Date.now(),
): Conversation[] | null {
  const key = savedSessionListKey(userId);
  if (key === null) return null;
  let raw: string | null;
  try {
    raw = window.localStorage.getItem(key);
  } catch {
    return null;
  }
  if (raw === null) return null;
  let entry: unknown;
  try {
    entry = JSON.parse(raw);
  } catch {
    entry = null;
  }
  if (
    !isSavedSessionList(entry) ||
    entry.savedAt > now ||
    now - entry.savedAt > SAVED_SESSION_LIST_MAX_AGE_MS
  ) {
    removeEntry(key);
    return null;
  }
  return entry.rows;
}

function writeSavedSessionList(
  key: string,
  data: ConversationsInfiniteData,
  sortBy: SessionSortBy,
): void {
  // Streamed updates patch rows in place, so the cache isn't in display order.
  const rows = data.pages
    .flatMap((page) => page.data)
    // A row still being created has no server session to open.
    .filter((row) => !row.provisional)
    .sort((a, b) => compareSessionRows(a, b, sortBy))
    .slice(0, SAVED_SESSION_LIST_MAX_ROWS);
  const entry: SavedSessionList = {
    version: SAVED_SESSION_LIST_VERSION,
    savedAt: Date.now(),
    rows,
  };
  try {
    window.localStorage.setItem(key, JSON.stringify(entry));
    writtenKeys.add(key);
  } catch {
    // Quota exceeded or storage disabled: keep the previous copy, if any.
  }
}

/** Remove every saved session list on this origin. */
export function clearSavedSessionLists(): void {
  for (const key of savedListKeys()) removeEntry(key);
}

/** On sign-out: remove every saved list, and stop every open page on this origin saving one. */
export function forgetSavedSessionLists(): void {
  savingStopped = true;
  try {
    window.localStorage.setItem(
      SIGN_OUT_GENERATION_KEY,
      `${Date.now()}-${Math.random().toString(36).slice(2)}`,
    );
  } catch {
    // Storage is unavailable, so other pages can't save either.
  }
  clearSavedSessionLists();
}

if (typeof window !== "undefined") {
  window.addEventListener(SERVER_SIGN_OUT_EVENT, forgetSavedSessionLists);
  window.addEventListener("storage", (event) => {
    if (event.key !== null && event.key !== SIGN_OUT_GENERATION_KEY) return;
    if (savingAllowed()) return;
    // Another page signed out; a write from here may have landed after its clear.
    for (const key of writtenKeys) removeEntry(key);
    writtenKeys.clear();
  });
}

/** Test-only: forget sign-outs, so this page may save again. */
export function resetSavedSessionListsForTests(): void {
  removeEntry(SIGN_OUT_GENERATION_KEY);
  pageGeneration = null;
  savingStopped = false;
  writtenKeys.clear();
}

/**
 * Keep `userId`'s saved list in step with every change to the list query at
 * `queryKey`: fetches, optimistic edits and their rollbacks, and streamed
 * updates. Writes are batched, and flushed when the page is hidden or closed.
 * A query without data never overwrites the saved copy. When the host turned
 * saving off, saved lists are removed instead.
 *
 * The server scope and the host's setting are read when saving starts. If
 * either changes later, this stops saving; a new call saves under the new scope.
 *
 * @returns Stops saving, after writing any pending change.
 */
export function saveSessionList(
  queryClient: QueryClient,
  queryKey: QueryKey,
  userId: string | null,
  sortBy: SessionSortBy,
): () => void {
  if (!getOmnigentPersistSessionList()) {
    clearSavedSessionLists();
    return () => {};
  }
  const key = savedSessionListKey(userId);
  if (key === null || !savingAllowed()) return () => {};
  // Leave nothing of another account that used this browser on this server.
  const server = serverOfKey(key);
  for (const other of savedListKeys()) {
    if (other !== key && serverOfKey(other) === server) removeEntry(other);
  }
  const queryHash = hashKey(queryKey);
  let saved: ConversationsInfiniteData | undefined;
  let timer: ReturnType<typeof setTimeout> | null = null;
  const save = () => {
    if (timer !== null) clearTimeout(timer);
    timer = null;
    if (!savingAllowed()) return;
    if (savedSessionListKey(userId) !== key) {
      if (!getOmnigentPersistSessionList()) clearSavedSessionLists();
      return;
    }
    const data = queryClient.getQueryData<ConversationsInfiniteData>(queryKey);
    if (data === undefined || data === saved) return;
    saved = data;
    writeSavedSessionList(key, data, sortBy);
  };
  const schedule = () => {
    timer ??= setTimeout(save, SAVED_SESSION_LIST_WRITE_DELAY_MS);
  };
  const saveIfHidden = () => {
    if (document.visibilityState === "hidden") save();
  };
  const unsubscribe = queryClient.getQueryCache().subscribe((event) => {
    if (
      event.type === "updated" &&
      event.query.queryHash === queryHash &&
      event.query.state.data !== saved
    ) {
      schedule();
    }
  });
  window.addEventListener("pagehide", save);
  document.addEventListener("visibilitychange", saveIfHidden);
  // The list may have loaded before the viewer was known.
  schedule();
  return () => {
    unsubscribe();
    window.removeEventListener("pagehide", save);
    document.removeEventListener("visibilitychange", saveIfHidden);
    save();
  };
}
