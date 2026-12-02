// Attachments of composer drafts and queued or unanswered messages, in IndexedDB: their text is in
// sessionStorage, which can't hold files. A duplicated tab copies sessionStorage, so any number of
// pages may hold records naming the same files. Each file is therefore written once, under an id
// of its own, and no page changes or deletes it: it expires once no page has used it for a day.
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
// The ids this page holds, with when it last marked each used. Pruning leaves them alone.
const held = new Map<string, number>();

let opening: Promise<IDBDatabase> | null = null;

function database(): Promise<IDBDatabase> {
  if (!globalThis.indexedDB) return Promise.reject(new Error("IndexedDB is unavailable"));
  opening ??= new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1);
    request.onupgradeneeded = () => {
      request.result.createObjectStore(FILES, { keyPath: "id" });
      request.result.createObjectStore(USES, { keyPath: "id" }).createIndex("at", "at");
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("Couldn't open saved attachments"));
  })
    .then(async (db) => {
      await pruneExpired(db);
      return db;
    })
    .catch((error: unknown) => {
      opening = null;
      throw error;
    });
  return opening;
}

/** Delete the files no page has used within the TTL, except those this page holds. */
async function pruneExpired(db: IDBDatabase): Promise<void> {
  const transaction = db.transaction([FILES, USES], "readwrite");
  const files = transaction.objectStore(FILES);
  const expired = IDBKeyRange.upperBound(Date.now() - SAVED_ATTACHMENTS_TTL_MS);
  const cursor = transaction.objectStore(USES).index("at").openCursor(expired);
  cursor.onsuccess = () => {
    const use = cursor.result;
    if (use === null) return;
    if (!held.has(String(use.primaryKey))) {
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
    (id) => now - (held.get(id) ?? -Infinity) >= REMARK_AFTER_MS,
  );
  for (const id of stale) held.set(id, now);
  return stale;
}

function markUsed(ids: readonly string[], now: number, transaction: IDBTransaction): void {
  for (const id of ids) transaction.objectStore(USES).put({ id, at: now } satisfies FileUse);
}

/**
 * Save `files` for the next page and return their ids, which a record lists in their place.
 * A file this page already saved or loaded isn't written again.
 */
export function saveAttachments(files: readonly File[]): string[] {
  const fresh: { id: string; file: File }[] = [];
  const ids = files.map((file) => {
    let id = fileIds.get(file);
    if (id === undefined) {
      id = randomUUID();
      fileIds.set(file, id);
      fresh.push({ id, file });
    }
    return id;
  });
  const now = Date.now();
  const marking = due(ids, now);
  if (marking.length === 0) return ids;
  inOrder(async () => {
    const saved = await Promise.all(
      fresh.map(async ({ id, file }): Promise<StoredFile> => ({ id, file: await savedFile(file) })),
    );
    const transaction = (await database()).transaction([FILES, USES], "readwrite");
    for (const record of saved) transaction.objectStore(FILES).put(record);
    markUsed(marking, now, transaction);
    await committed(transaction);
  }).catch(() => {
    // Not saved (no IndexedDB, or no room): a reload brings back the text alone. The next save of
    // these files writes them again, under new ids.
    for (const { id, file } of fresh) {
      fileIds.delete(file);
      held.delete(id);
    }
  });
  return ids;
}

/**
 * Mark the files with `ids`, which this page's records name, as used and keep them from expiring
 * while it is open. For the records a page finds when it loads.
 */
export function holdAttachments(ids: readonly string[]): void {
  const now = Date.now();
  const marking = due(ids, now);
  if (marking.length === 0 || !globalThis.indexedDB) return;
  inOrder(async () => {
    const transaction = (await database()).transaction(USES, "readwrite");
    markUsed(marking, now, transaction);
    await committed(transaction);
  }).catch(() => {});
}

/**
 * The saved files with `ids`, leaving out ids with none (expired, or never saved), each marked
 * used. Null if storage couldn't be read, so the caller can keep the ids for a later page.
 * Never rejects.
 */
export function loadAttachments(ids: readonly string[]): Promise<Map<string, File> | null> {
  if (ids.length === 0) return Promise.resolve(new Map());
  const now = Date.now();
  for (const id of ids) held.set(id, held.get(id) ?? now);
  return inOrder(async () => {
    const transaction = (await database()).transaction([FILES, USES], "readwrite");
    const found = new Map<string, File>();
    for (const id of new Set(ids)) {
      const reading = transaction.objectStore(FILES).get(id);
      reading.onsuccess = () => {
        const record = reading.result as StoredFile | undefined;
        if (!record) return;
        const file = restoredFile(record.file);
        fileIds.set(file, id);
        found.set(id, file);
      };
    }
    markUsed([...new Set(ids)], now, transaction);
    for (const id of ids) held.set(id, now);
    await committed(transaction);
    return found;
  }).catch(() => null);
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
  held.clear();
  await inOrder(async () => {
    if (!globalThis.indexedDB) return;
    const transaction = (await database()).transaction([FILES, USES], "readwrite");
    transaction.objectStore(FILES).clear();
    transaction.objectStore(USES).clear();
    await committed(transaction);
  });
}
