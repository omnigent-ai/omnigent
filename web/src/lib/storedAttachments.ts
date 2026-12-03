// Draft and queued-message attachments in IndexedDB; their text is in sessionStorage, which can't
// hold files. Duplicated tabs can share records, so no page changes or deletes a saved file: each
// is written once under its own id and expires once no page has used it for a day.
import { committed, restoredFile, savedFile, type SavedFile } from "./indexedDbFiles";
import { randomUUID } from "./randomUUID";

const DATABASE = "omnigent-composer-files";
const FILES = "files";
// When each file was last used, apart from its bytes so marking a use is cheap.
const USES = "uses";

/** A file no page has used for this long is deleted when another page opens storage. */
export const SAVED_ATTACHMENTS_TTL_MS = 24 * 60 * 60_000;
// How often a page marks the files it holds as used again, so an open page's files don't expire.
const REMARK_AFTER_MS = SAVED_ATTACHMENTS_TTL_MS / 4;
// A write that failed (no room, say) isn't tried again on every keystroke's save.
const RETRY_WRITE_AFTER_MS = 60_000;

interface StoredFile {
  id: string;
  file: SavedFile;
}

interface FileUse {
  id: string;
  at: number;
}

// The id of each file this page saved or loaded. A File keeps its id wherever it moves (draft,
// queue, unanswered send), so moving it writes nothing.
let fileIds = new WeakMap<File, string>();
// The File behind each id while something on this page still holds it, to write back bytes
// another page deleted.
const liveFiles = new Map<string, WeakRef<File>>();
// Ids whose bytes this page has seen stored, ids whose bytes it is writing now, and when a write
// of an id last failed.
const stored = new Set<string>();
const writing = new Set<string>();
const failedWrites = new Map<string, number>();
// When this page last marked each id used.
const marked = new Map<string, number>();
// Ids this page saved, loaded or named; its own prune leaves them alone.
const held = new Set<string>();
// The ids each part of this page names in its records (see `trackAttachments`).
const trackers = new Set<() => Iterable<string>>();
let remarkTimer: ReturnType<typeof setInterval> | null = null;

let opening: Promise<IDBDatabase> | null = null;

function database(): Promise<IDBDatabase> {
  if (!globalThis.indexedDB) return Promise.reject(new Error("IndexedDB is unavailable"));
  if (opening) return opening;
  const open: Promise<IDBDatabase> = new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1);
    request.onupgradeneeded = () => {
      request.result.createObjectStore(FILES, { keyPath: "id" });
      request.result.createObjectStore(USES, { keyPath: "id" }).createIndex("at", "at");
    };
    request.onsuccess = () => {
      const db = request.result;
      // A connection the browser closed, or one another page needs gone to delete or upgrade the
      // database, can't run transactions: the next operation opens a new one. Files this page
      // saw stored may be gone with it, so later saves write them again.
      const forget = () => {
        if (opening === open) opening = null;
        stored.clear();
        marked.clear();
      };
      db.onclose = forget;
      db.onversionchange = () => {
        db.close();
        forget();
      };
      resolve(db);
    };
    request.onerror = () => reject(request.error ?? new Error("Couldn't open saved attachments"));
  })
    .then(async (db) => {
      await pruneExpired(db);
      return db;
    })
    .catch((error: unknown) => {
      if (opening === open) opening = null;
      throw error;
    });
  opening = open;
  return open;
}

/** Delete the files no page has used within the TTL, except those this page holds. */
async function pruneExpired(db: IDBDatabase): Promise<void> {
  const keep = new Set([...held, ...trackedIds()]);
  const transaction = db.transaction([FILES, USES], "readwrite");
  const files = transaction.objectStore(FILES);
  const expired = IDBKeyRange.upperBound(Date.now() - SAVED_ATTACHMENTS_TTL_MS);
  const cursor = transaction.objectStore(USES).index("at").openCursor(expired);
  cursor.onsuccess = () => {
    const use = cursor.result;
    if (use === null) return;
    if (!keep.has(String(use.primaryKey))) {
      files.delete(use.primaryKey);
      use.delete();
    }
    use.continue();
  };
  // A failed prune only leaves the files for a later page to delete.
  await committed(transaction).catch(() => {});
}

// One operation at a time, in call order, so a load can't overtake the save before it.
let queue: Promise<void> = Promise.resolve();

function inOrder<T>(operation: () => Promise<T>): Promise<T> {
  const result = queue.then(operation);
  queue = result.then(
    () => undefined,
    () => undefined,
  );
  return result;
}

/** The ids of `ids` this page last marked used too long ago (or never), now marked. */
function due(ids: Iterable<string>, now: number): string[] {
  const stale = [...new Set(ids)].filter(
    (id) => now - (marked.get(id) ?? -Infinity) >= REMARK_AFTER_MS,
  );
  for (const id of stale) marked.set(id, now);
  return stale;
}

/** Mark the stored files with `ids` used, returning the ids whose bytes are gone. */
async function markUsed(db: IDBDatabase, ids: readonly string[], now: number): Promise<string[]> {
  const missing: string[] = [];
  const transaction = db.transaction([FILES, USES], "readwrite");
  for (const id of ids) {
    const present = transaction.objectStore(FILES).getKey(id);
    present.onsuccess = () => {
      if (present.result === undefined) {
        missing.push(id);
        return;
      }
      transaction.objectStore(USES).put({ id, at: now } satisfies FileUse);
    };
  }
  await committed(transaction);
  for (const id of missing) stored.delete(id);
  for (const id of ids) if (!missing.includes(id)) stored.add(id);
  return missing;
}

/** Write the bytes of `files`, keyed by id, and mark them used. */
async function writeFiles(
  db: IDBDatabase,
  files: readonly (readonly [string, File])[],
  now: number,
): Promise<void> {
  if (files.length === 0) return;
  const records = await Promise.all(
    files.map(async ([id, file]): Promise<StoredFile> => ({ id, file: await savedFile(file) })),
  );
  const transaction = db.transaction([FILES, USES], "readwrite");
  for (const record of records) {
    transaction.objectStore(FILES).put(record);
    transaction.objectStore(USES).put({ id: record.id, at: now } satisfies FileUse);
  }
  await committed(transaction);
  for (const record of records) {
    stored.add(record.id);
    failedWrites.delete(record.id);
  }
}

/** The ids of `ids` with a File something on this page still holds, with that File. */
function heldFiles(ids: readonly string[]): (readonly [string, File])[] {
  return ids.flatMap((id) => {
    const file = liveFiles.get(id)?.deref();
    return file ? [[id, file] as const] : [];
  });
}

/**
 * Save `files` for the next page and return their ids, which a record lists in their place.
 * A file this page already saved or loaded isn't written again unless its bytes have gone.
 */
export function saveAttachments(files: readonly File[]): string[] {
  // Without IndexedDB nothing can be saved, so a record mustn't name files no page can load.
  if (!globalThis.indexedDB) return [];
  const byId = new Map<string, File>();
  const ids = files.map((file) => {
    let id = fileIds.get(file);
    if (id === undefined) {
      id = randomUUID();
      fileIds.set(file, id);
    }
    byId.set(id, file);
    liveFiles.set(id, new WeakRef(file));
    held.add(id);
    return id;
  });
  if (ids.length > 0 && trackers.size > 0)
    remarkTimer ??= setInterval(remarkTracked, REMARK_AFTER_MS);
  const now = Date.now();
  const unwritten = [...byId.keys()].filter(
    (id) =>
      !stored.has(id) &&
      !writing.has(id) &&
      now - (failedWrites.get(id) ?? -Infinity) >= RETRY_WRITE_AFTER_MS,
  );
  const checking = due(
    [...byId.keys()].filter((id) => stored.has(id)),
    now,
  );
  if (unwritten.length === 0 && checking.length === 0) return ids;
  for (const id of unwritten) {
    writing.add(id);
    marked.set(id, now);
  }
  inOrder(async () => {
    const db = await database();
    // Another page deletes a file once no page has used it for a day, even if this page sat
    // idle holding it; the File is still here, so it can be written back.
    const gone = checking.length > 0 ? await markUsed(db, checking, now) : [];
    await writeFiles(
      db,
      [...unwritten, ...gone].map((id) => [id, byId.get(id)!] as const),
      now,
    );
  })
    .catch(() => {
      // Not saved (no room, say): a reload brings back the text alone, unless a later save of
      // these files, by this or any other record, gets them in.
      for (const id of [...unwritten, ...checking]) marked.delete(id);
      for (const id of unwritten) failedWrites.set(id, now);
    })
    .finally(() => {
      for (const id of unwritten) writing.delete(id);
    });
  return ids;
}

/**
 * The saved files with `ids`, leaving out ids with none (expired, or never saved), each marked
 * used. Null if storage couldn't be read, so the caller can keep the ids for a later page.
 * Never rejects.
 */
export async function loadAttachments(ids: readonly string[]): Promise<Map<string, File> | null> {
  if (ids.length === 0) return new Map();
  const unique = [...new Set(ids)];
  for (const id of unique) held.add(id);
  const now = Date.now();
  const found = await inOrder(async () => {
    const transaction = (await database()).transaction(FILES, "readonly");
    const files = new Map<string, File>();
    for (const id of unique) {
      const reading = transaction.objectStore(FILES).get(id);
      reading.onsuccess = () => {
        const record = reading.result as StoredFile | undefined;
        if (!record) return;
        const file = restoredFile(record.file);
        fileIds.set(file, id);
        liveFiles.set(id, new WeakRef(file));
        files.set(id, file);
      };
    }
    await committed(transaction);
    for (const id of files.keys()) stored.add(id);
    return files;
  }).catch(() => null);
  if (found === null) return null;
  // Separately from the read, so a failed mark (no room, say) only lets these expire sooner.
  const marking = due(found.keys(), now);
  if (marking.length > 0)
    inOrder(async () => markUsed(await database(), marking, now)).catch(() => {});
  return found;
}

function trackedIds(): Set<string> {
  const ids = new Set<string>();
  for (const named of trackers) for (const id of named()) ids.add(id);
  return ids;
}

/** Mark the files this page's records name used, if this page hasn't for a while. */
function remarkTracked(): void {
  if (!globalThis.indexedDB) return;
  const ids = trackedIds();
  if (ids.size === 0) {
    if (remarkTimer !== null) clearInterval(remarkTimer);
    remarkTimer = null;
    return;
  }
  // A page can stay open, untouched, for longer than the TTL: keep marking on a timer.
  remarkTimer ??= setInterval(remarkTracked, REMARK_AFTER_MS);
  for (const id of ids) held.add(id);
  const now = Date.now();
  const marking = due(ids, now);
  if (marking.length === 0) return;
  inOrder(async () => {
    const db = await database();
    // A page whose timers were held back (a suspended tab) can find files it still holds deleted
    // by another page; it writes back those it has.
    await writeFiles(db, heldFiles(await markUsed(db, marking, now)), now);
  }).catch(() => {
    for (const id of marking) marked.delete(id);
  });
}

/**
 * Keep the files `named` lists (ids this page's records name) from expiring while the page is
 * open: they are marked used now, every few hours, and when the page is shown again.
 */
export function trackAttachments(named: () => Iterable<string>): void {
  if (trackers.size === 0 && typeof document !== "undefined") {
    // Hidden pages can have their timers held back.
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") remarkTracked();
    });
  }
  trackers.add(named);
  remarkTracked();
}

/** Open storage, deleting expired files, without waiting for it. Once per page is enough. */
export function pruneSavedAttachments(): void {
  if (!globalThis.indexedDB) return;
  inOrder(() => database()).catch(() => {});
}

/** Resolves once every save and load asked for so far has finished. */
export function savedAttachmentsSettled(): Promise<void> {
  return queue;
}

/** Delete every saved attachment and forget what this page saved, for isolated tests. */
export async function resetStoredAttachments(): Promise<void> {
  fileIds = new WeakMap();
  liveFiles.clear();
  stored.clear();
  failedWrites.clear();
  writing.clear();
  marked.clear();
  held.clear();
  if (remarkTimer !== null) clearInterval(remarkTimer);
  remarkTimer = null;
  await inOrder(async () => {
    if (!globalThis.indexedDB) return;
    const transaction = (await database()).transaction([FILES, USES], "readwrite");
    transaction.objectStore(FILES).clear();
    transaction.objectStore(USES).clear();
    await committed(transaction);
  });
}
