// The files of queued messages, in IndexedDB under each message's random id, so a reload can
// hand them back with the text `unsentSends` keeps (sessionStorage can't hold file bytes).
// A restore leaves its record: a duplicated tab shares this store but may still queue it.
import { requestResult, transactionDone } from "./indexedDbRequests";

const QUEUED_ATTACHMENTS_DATABASE = "omnigent-queued-attachments";
const STORE = "attachments";
const SAVED_AT_INDEX = "savedAt";
/** Records older than this are dropped at the next save or load, e.g. from a closed tab. */
export const QUEUED_ATTACHMENTS_TTL_MS = 24 * 60 * 60_000;
/** How long a load may hold up a session's bind before it goes on without the files. */
export const QUEUED_ATTACHMENTS_LOAD_TIMEOUT_MS = 2_000;

interface StoredFile {
  name: string;
  type: string;
  lastModified: number;
  bytes: ArrayBuffer;
}

interface StoredAttachments {
  stableId: string;
  files: StoredFile[];
  savedAt: number;
}

let opening: Promise<IDBDatabase> | null = null;

function database(): Promise<IDBDatabase> {
  if (!globalThis.indexedDB) return Promise.reject(new Error("IndexedDB is unavailable"));
  opening ??= new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(QUEUED_ATTACHMENTS_DATABASE, 1);
    request.onupgradeneeded = () =>
      request.result
        .createObjectStore(STORE, { keyPath: "stableId" })
        .createIndex(SAVED_AT_INDEX, SAVED_AT_INDEX);
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("Couldn't open queued attachments"));
  }).catch((error: unknown) => {
    opening = null;
    throw error;
  });
  return opening;
}

function dropExpired(store: IDBObjectStore): void {
  const expired = IDBKeyRange.upperBound(Date.now() - QUEUED_ATTACHMENTS_TTL_MS);
  const cursor = store.index(SAVED_AT_INDEX).openKeyCursor(expired);
  cursor.onsuccess = () => {
    if (!cursor.result) return;
    store.delete(cursor.result.primaryKey);
    cursor.result.continue();
  };
}

// Each message's writes run in order, so a forget never lands before the save it follows.
const writes = new Map<string, Promise<void>>();

function inOrder(stableId: string, write: () => Promise<void>): Promise<void> {
  const next = (writes.get(stableId) ?? Promise.resolve()).then(write).catch(() => {
    // Storage full or unavailable: a reload loses the files, as before.
  });
  writes.set(stableId, next);
  void next.then(() => {
    if (writes.get(stableId) === next) writes.delete(stableId);
  });
  return next;
}

/** Keep a queued message's files for the next load of this browser. */
export function saveQueuedAttachments(stableId: string, files: readonly File[]): Promise<void> {
  return inOrder(stableId, async () => {
    // Read before the transaction opens: it commits once it has nothing left to do.
    const stored = await Promise.all(
      files.map(async (file) => ({
        name: file.name,
        type: file.type,
        lastModified: file.lastModified,
        bytes: await file.arrayBuffer(),
      })),
    );
    const transaction = (await database()).transaction(STORE, "readwrite");
    const store = transaction.objectStore(STORE);
    dropExpired(store);
    store.put({ stableId, files: stored, savedAt: Date.now() } satisfies StoredAttachments);
    await transactionDone(transaction);
  });
}

/** Drop a message's files once it leaves the queue. */
export function forgetQueuedAttachments(stableId: string): Promise<void> {
  return inOrder(stableId, async () => {
    const transaction = (await database()).transaction(STORE, "readwrite");
    transaction.objectStore(STORE).delete(stableId);
    await transactionDone(transaction);
  });
}

async function readQueuedAttachments(stableIds: readonly string[]): Promise<Map<string, File[]>> {
  await Promise.all(stableIds.map((stableId) => writes.get(stableId)));
  const transaction = (await database()).transaction(STORE, "readwrite");
  const store = transaction.objectStore(STORE);
  dropExpired(store);
  const records = await Promise.all(
    stableIds.map((stableId) => requestResult<StoredAttachments | undefined>(store.get(stableId))),
  );
  const cutoff = Date.now() - QUEUED_ATTACHMENTS_TTL_MS;
  return new Map(
    records.flatMap((record) =>
      record && record.savedAt > cutoff
        ? [
            [
              record.stableId,
              record.files.map(
                (file) =>
                  new File([file.bytes], file.name, {
                    type: file.type,
                    lastModified: file.lastModified,
                  }),
              ),
            ] as const,
          ]
        : [],
    ),
  );
}

/**
 * The files kept for these queued messages, by message id. Never rejects: a store that fails
 * or takes longer than `QUEUED_ATTACHMENTS_LOAD_TIMEOUT_MS` yields no files.
 */
export function loadQueuedAttachments(stableIds: readonly string[]): Promise<Map<string, File[]>> {
  if (stableIds.length === 0) return Promise.resolve(new Map());
  return new Promise((resolve) => {
    const timer = setTimeout(() => resolve(new Map()), QUEUED_ATTACHMENTS_LOAD_TIMEOUT_MS);
    readQueuedAttachments(stableIds)
      .catch(() => new Map<string, File[]>())
      .then((files) => {
        clearTimeout(timer);
        resolve(files);
      });
  });
}

/** Empty the store and reconnect, for isolated tests. */
export async function resetQueuedAttachmentsForTests(): Promise<void> {
  void opening?.then(
    (connection) => connection.close(),
    () => undefined,
  );
  opening = null;
  writes.clear();
  if (!globalThis.indexedDB) return;
  const transaction = (await database()).transaction(STORE, "readwrite");
  transaction.objectStore(STORE).clear();
  await transactionDone(transaction);
}
