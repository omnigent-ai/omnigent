// Attachments of composer drafts and queued or unanswered messages, in IndexedDB: their text is in
// sessionStorage, which can't hold files. A duplicated tab copies that, so each page saves under
// keys of its own and leaves another page's alone until Web Locks show that page has gone.
import { committed, restoredFile, savedFile, type SavedFile } from "./indexedDbFiles";
import { randomUUID } from "./randomUUID";

const DATABASE = "omnigent-composer-attachments";
const STORE = "attachments";
const PAGE_LOCK = "omnigent-composer-attachments-page:";

/** A load deletes records it doesn't ask for saved longer ago than this, but an open page's. */
export const SAVED_ATTACHMENTS_TTL_MS = 24 * 60 * 60_000;

interface SavedAttachments {
  key: string;
  /** When they were last saved. */
  savedAt: number;
  files: SavedFile[];
}

const page = randomUUID();
const ownerOf = (key: string) => key.split("/", 1)[0];

/** The key this page saves `name`'s attachments under. */
export function attachmentsKey(name: string): string {
  return `${page}/${name}`;
}

const hasLocks = () => typeof navigator !== "undefined" && !!navigator.locks?.query;
let pageLock: Promise<void> | null = null;

/** Hold this page's lock for as long as it's open (the browser drops it when the page goes). */
function holdPageLock(): Promise<void> {
  if (!hasLocks()) return Promise.resolve();
  pageLock ??= new Promise<void>((held) => {
    navigator.locks
      .request(PAGE_LOCK + page, () => {
        held();
        return new Promise<never>(() => {});
      })
      // Locks refused here (an opaque origin, say): save as without Web Locks.
      .catch(() => held());
  });
  return pageLock;
}

/** The pages open now, by their locks; null without Web Locks, when any may be. */
async function openPages(): Promise<ReadonlySet<string> | null> {
  if (!hasLocks()) return null;
  try {
    const { held = [] } = await navigator.locks.query();
    return new Set(
      held.flatMap(({ name = "" }) =>
        name.startsWith(PAGE_LOCK) ? [name.slice(PAGE_LOCK.length)] : [],
      ),
    );
  } catch {
    return null;
  }
}

/** Whether `key` is another page's that has gone, so this page may delete it. */
const pageGone = (key: string, open: ReadonlySet<string> | null) =>
  ownerOf(key) !== page && open !== null && !open.has(ownerOf(key));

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

// The files each of this page's keys holds, as it last saved them.
const known = new Map<string, readonly File[]>();

const sameFiles = (first: readonly File[], second: readonly File[]) =>
  first.length === second.length && first.every((file, index) => file === second[index]);

/** Save `files` under `key` (see `attachmentsKey`), replacing what it held; none deletes them. */
export function saveAttachments(key: string, files: readonly File[]): void {
  if (files.length === 0) {
    forgetAttachments(key);
    return;
  }
  if (sameFiles(known.get(key) ?? [], files)) return;
  known.set(key, files);
  inOrder(async () => {
    await holdPageLock();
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

/** Delete the attachments saved under `key`, unless it's another page's still open. */
export function forgetAttachments(key: string): void {
  known.delete(key);
  inOrder(async () => {
    if (ownerOf(key) !== page && !pageGone(key, await openPages())) return;
    const objects = await store("readwrite");
    objects.delete(key);
    await committed(objects.transaction);
  }).catch(() => {});
}

/**
 * Read `keys`, pruning expired records not among them; `take` copies each to a new own key.
 * Null if that failed (no room for the copies, say), leaving the records as they were.
 */
function read(
  keys: readonly string[],
  take: boolean,
): Promise<Map<string, SavedAttachments> | null> {
  const requested = new Set(keys);
  return inOrder(async () => {
    if (take) await holdPageLock();
    const open = await openPages();
    const objects = await store("readwrite");
    const now = Date.now();
    const expired = now - SAVED_ATTACHMENTS_TTL_MS;
    const pruning = objects.index("savedAt").openKeyCursor(IDBKeyRange.upperBound(expired));
    pruning.onsuccess = () => {
      const cursor = pruning.result;
      if (cursor === null) return;
      const key = String(cursor.primaryKey);
      const owner = ownerOf(key);
      if (!requested.has(key) && owner !== page && (open === null || !open.has(owner))) {
        objects.delete(key);
      }
      cursor.continue();
    };
    const found = new Map<string, SavedAttachments>();
    for (const key of keys) {
      const reading = objects.get(key);
      reading.onsuccess = () => {
        const record = reading.result as SavedAttachments | undefined;
        if (!record) return;
        if (!take) {
          found.set(key, record);
          return;
        }
        const copy = { key: attachmentsKey(randomUUID()), savedAt: now, files: record.files };
        objects.put(copy);
        found.set(key, copy);
      };
    }
    await committed(objects.transaction);
    return found;
  }).catch(() => null);
}

/** The attachments saved under each of `keys`, leaving out keys with none. Never rejects. */
export async function loadAttachments(keys: readonly string[]): Promise<Map<string, File[]>> {
  if (keys.length === 0) return new Map();
  const found = (await read(keys, false)) ?? new Map<string, SavedAttachments>();
  return new Map([...found].map(([key, record]) => [key, record.files.map(restoredFile)]));
}

/**
 * Like `loadAttachments`, but each key's files are now also saved under a new key of this page's
 * (`key`), which this page may change. The old key keeps them, for any other page that started
 * with it, until they expire. Null if they couldn't be copied.
 */
export async function takeAttachments(
  keys: readonly string[],
): Promise<Map<string, { key: string; files: File[] }> | null> {
  if (keys.length === 0) return new Map();
  const found = await read(keys, true);
  if (found === null) return null;
  return new Map(
    [...found].map(([key, record]) => {
      const files = record.files.map(restoredFile);
      known.set(record.key, files);
      return [key, { key: record.key, files }];
    }),
  );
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
