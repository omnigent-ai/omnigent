// Attachments of composer drafts and queued or unanswered messages, in IndexedDB. Their text is
// in sessionStorage, which can't hold files, so a reload would otherwise bring back the text alone.
import { committed, restoredFile, savedFile, type SavedFile } from "./indexedDbFiles";

const DATABASE = "omnigent-composer-attachments";
const STORE = "attachments";

/** Saved attachments older than this, anyone's, are deleted when a page next loads some. */
export const SAVED_ATTACHMENTS_TTL_MS = 24 * 60 * 60_000;

interface SavedAttachments {
  key: string;
  /** When they were last saved. */
  savedAt: number;
  files: SavedFile[];
}

let opening: Promise<IDBDatabase> | null = null;

function database(): Promise<IDBDatabase> {
  if (!globalThis.indexedDB) return Promise.reject(new Error("IndexedDB is unavailable"));
  opening ??= new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1);
    request.onupgradeneeded = () =>
      request.result.createObjectStore(STORE, { keyPath: "key" }).createIndex("savedAt", "savedAt");
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("Couldn't open saved attachments"));
  }).catch((error: unknown) => {
    opening = null;
    throw error;
  });
  return opening;
}

async function store(mode: IDBTransactionMode): Promise<IDBObjectStore> {
  return (await database()).transaction(STORE, mode).objectStore(STORE);
}

// One operation at a time, in call order, so a delete can't overtake the save before it.
let queue: Promise<void> = Promise.resolve();

function inOrder<T>(operation: () => Promise<T>): Promise<T> {
  const result = queue.then(operation);
  queue = result.then(
    () => undefined,
    () => undefined,
  );
  return result;
}

// The files each key holds, as this page last saved or loaded them.
const known = new Map<string, readonly File[]>();

const sameFiles = (first: readonly File[], second: readonly File[]) =>
  first.length === second.length && first.every((file, index) => file === second[index]);

/** Save `files` under `key`, replacing what it held; an empty list deletes them. */
export function saveAttachments(key: string, files: readonly File[]): void {
  if (files.length === 0) {
    forgetAttachments(key);
    return;
  }
  if (sameFiles(known.get(key) ?? [], files)) return;
  known.set(key, files);
  inOrder(async () => {
    const record: SavedAttachments = {
      key,
      savedAt: Date.now(),
      files: await Promise.all(files.map(savedFile)),
    };
    const objects = await store("readwrite");
    objects.put(record);
    await committed(objects.transaction);
  }).catch(() => {
    // Not saved (no IndexedDB, or no room): a reload brings back the text alone.
    if (known.get(key) === files) known.delete(key);
  });
}

/** Delete the attachments saved under `key`. */
export function forgetAttachments(key: string): void {
  known.delete(key);
  inOrder(async () => {
    const objects = await store("readwrite");
    objects.delete(key);
    await committed(objects.transaction);
  }).catch(() => {});
}

/** The attachments saved under each of `keys`, leaving out keys with none. Never rejects. */
export async function loadAttachments(keys: readonly string[]): Promise<Map<string, File[]>> {
  if (keys.length === 0) return new Map();
  const loaded = await inOrder(async () => {
    const objects = await store("readwrite");
    const expired = Date.now() - SAVED_ATTACHMENTS_TTL_MS;
    const pruning = objects.index("savedAt").openKeyCursor(IDBKeyRange.upperBound(expired));
    pruning.onsuccess = () => {
      const cursor = pruning.result;
      if (cursor === null) return;
      objects.delete(cursor.primaryKey);
      cursor.continue();
    };
    const found = new Map<string, File[]>();
    for (const key of keys) {
      const reading = objects.get(key);
      reading.onsuccess = () => {
        const record = reading.result as SavedAttachments | undefined;
        if (record && record.savedAt > expired) found.set(key, record.files.map(restoredFile));
      };
    }
    await committed(objects.transaction);
    return found;
  }).catch(() => new Map<string, File[]>());
  for (const [key, files] of loaded) known.set(key, files);
  return loaded;
}

/** Resolves once every save and delete asked for so far has finished. */
export function savedAttachmentsSettled(): Promise<void> {
  return queue;
}

/** Delete every saved attachment, for isolated tests. */
export async function resetStoredAttachments(): Promise<void> {
  known.clear();
  await inOrder(async () => {
    if (!globalThis.indexedDB) return;
    const objects = await store("readwrite");
    objects.clear();
    await committed(objects.transaction);
  });
}
