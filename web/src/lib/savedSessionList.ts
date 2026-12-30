// A copy of the viewer's own session list in localStorage, per server and viewer,
// shown after a reload only while `GET /v1/sessions` fails. A normal load never
// reads it.

import { hashKey, type QueryClient, type QueryKey } from "@tanstack/react-query";
import type { Conversation, SessionSortBy } from "@/hooks/useConversations";
import { durableServerScope } from "./durableServerScope";
import { getOmnigentPersistSessionList } from "./host";
import type { ConversationsInfiniteData } from "./sessionListCache";
import { filterSessionScope } from "./sessionVisibility";
import { compareSessionRows } from "./sidebarData";

const STORAGE_PREFIX = "omnigent:session-list:v1:";
const SAVED_SESSION_LIST_VERSION = 1;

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

type FieldCheck = (value: unknown) => boolean;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

const isString: FieldCheck = (value) => typeof value === "string";
const isNumber: FieldCheck = (value) => typeof value === "number";
const isBoolean: FieldCheck = (value) => typeof value === "boolean";
const optional =
  (check: FieldCheck): FieldCheck =>
  (value) =>
    value === undefined || check(value);
// Streamed updates turn nulls to undefined, so a nullable field may also be absent.
const nullable =
  (check: FieldCheck): FieldCheck =>
  (value) =>
    value == null || check(value);
const hasFields =
  (fields: Record<string, FieldCheck>): FieldCheck =>
  (value) =>
    isRecord(value) && Object.entries(fields).every(([field, check]) => check(value[field]));

const isStringRecord: FieldCheck = (value) =>
  isRecord(value) && Object.values(value).every(isString);

const isFamily = hasFields({
  id: isString,
  representative_id: nullable(isString),
  representative_title: nullable(isString),
  role_created: optional(isBoolean),
  pinned: isBoolean,
  pinned_at: nullable(isString),
});
const isPullRequest = hasFields({
  url: isString,
  provider: isString,
  provider_display: nullable(isStringRecord),
  repository: isString,
  number: isNumber,
  title: nullable(isString),
  state: nullable(isString),
  is_draft: optional(isBoolean),
  state_checked_at: nullable(isNumber),
});

// Every field the sidebar may read, so a malformed copy can't break its render.
// Only fields every source of rows carries are required: `GET /v1/sessions`
// omits null fields and `object`, streamed rows arrive with nulls turned to
// undefined, and rows the client builds carry fewer fields.
const SAVED_ROW_FIELDS: { [Field in keyof Conversation]-?: FieldCheck } = {
  family: nullable(isFamily),
  id: isString,
  object: optional((value) => value === "conversation"),
  title: nullable(isString),
  created_at: isNumber,
  updated_at: isNumber,
  labels: isStringRecord,
  permission_level: nullable(isNumber),
  owner: nullable(isString),
  runner_id: nullable(isString),
  host_id: nullable(isString),
  workspace: nullable(isString),
  agent_id: optional(isString),
  agent_name: nullable(isString),
  harness: nullable(isString),
  pending_elicitations_count: optional(isNumber),
  pending_elicitations_revision: optional(isNumber),
  background_work_running: optional(isBoolean),
  blocked_on: nullable(isString),
  open_question_count: optional(isNumber),
  // Servers also report statuses this client doesn't name, such as "waiting".
  status: optional(isString),
  runner_online: nullable(isBoolean),
  host_online: nullable(isBoolean),
  git_branch: nullable(isString),
  archived: optional(isBoolean),
  provisional: optional(isBoolean),
  nested_draft_source_id: optional(isString),
  project_draft_name: optional(isString),
  comments_count: optional(isNumber),
  comments_updated_at: nullable(isNumber),
  pull_request: nullable(isPullRequest),
  additional_pull_request_numbers: nullable(
    (value) => Array.isArray(value) && value.every(isNumber),
  ),
  pull_requests_synced: nullable(isBoolean),
  shared_with_others: nullable(isBoolean),
  viewer_last_seen: nullable(isNumber),
  viewer_unread: optional(isBoolean),
  viewer_read_state_revision: nullable(isNumber),
  search_snippet: nullable(isString),
  parent_session_id: nullable(isString),
  project_id: nullable(isString),
};

const hasSavedRowFields = hasFields(SAVED_ROW_FIELDS);

function isSavedRow(value: unknown): value is Conversation {
  return hasSavedRowFields(value);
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
  userId: string | null,
): void {
  // Older servers return other owners' rows here too; keep the viewer's own,
  // as the list shows them, before the cap.
  const rows = filterSessionScope(
    data.pages.flatMap((page) => page.data),
    "mine",
    userId,
  )
    // A row still being created has no server session to open.
    .filter((row) => !row.provisional)
    // Streamed updates patch rows in place, so the cache isn't in display order.
    .sort((a, b) => compareSessionRows(a, b, sortBy))
    .slice(0, SAVED_SESSION_LIST_MAX_ROWS);
  const entry: SavedSessionList = {
    version: SAVED_SESSION_LIST_VERSION,
    savedAt: Date.now(),
    rows,
  };
  try {
    window.localStorage.setItem(key, JSON.stringify(entry));
  } catch {
    // Quota exceeded or storage disabled: keep the previous copy, if any.
  }
}

/** Remove every saved session list on this origin. */
function clearSavedSessionLists(): void {
  for (const key of savedListKeys()) removeEntry(key);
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
  if (key === null) return () => {};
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
    if (savedSessionListKey(userId) !== key) {
      if (!getOmnigentPersistSessionList()) clearSavedSessionLists();
      return;
    }
    const data = queryClient.getQueryData<ConversationsInfiniteData>(queryKey);
    if (data === undefined || data === saved) return;
    saved = data;
    writeSavedSessionList(key, data, sortBy, userId);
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
