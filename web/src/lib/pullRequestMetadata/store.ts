// The catalog's IndexedDB copy: one namespace per server and viewer, written one transaction per
// flush that merges with what other tabs wrote and refuses a namespace another tab revoked.

import { durableServerScope } from "@/lib/durableServerScope";
import { getOmnigentPersistSessionList } from "@/lib/host";
import { requestResult, transactionDone } from "@/lib/indexedDbRequests";

import { mergeEntries } from "./merge";
import type { CatalogEntry, CatalogKey, EffectiveReader, SessionHost } from "./types";
import { parseStoredEntry, validLogin } from "./validate";

export const PULL_REQUEST_METADATA_DATABASE = "omnigent-pr-metadata";
const ENTRIES = "entries";
const NAMESPACES = "namespaces";
export const MAX_STORED_ENTRIES = 1000;
export const MAX_ENTRY_BYTES = 4 * 1024;
export const MAX_NAMESPACE_BYTES = 2 * 1024 * 1024;
// Eviction goes this far below a cap, so the next flushes don't evict again.
const EVICT_TO = 0.9;

/** Whose kept data a store holds: one server, through one API base path, for one viewer. */
export interface Namespace {
  id: string;
  scope: string;
  userId: string;
}

interface StoredEntry {
  id: string;
  namespace: string;
  lastUsedAt: number;
  size: number;
  entry: CatalogEntry;
}

interface StoredNamespace {
  namespace: string;
  scope: string;
  userId: string;
  generation: string;
  effectiveReaders: Record<string, EffectiveReader>;
  /** By session: its current host, which every tab and a reload must agree on. */
  sessionHosts?: Record<string, SessionHost>;
  /** By the scheduler's reader key: when each of its calls in the last minute was sent. */
  rateWindow?: Record<string, number[]>;
  revokedAt?: number;
}

/**
 * The namespace for `userId` on this server, or null to keep nothing on this device: the
 * server has no stable identity, the viewer is unknown, or the host turned list saving off.
 */
export function pullRequestMetadataNamespace(userId: string | null): Namespace | null {
  const scope = durableServerScope();
  if (!scope || !userId || !getOmnigentPersistSessionList()) return null;
  return { id: JSON.stringify(["v1", scope, userId]), scope, userId };
}

export function entryId(namespace: string, key: CatalogKey): string {
  const { sessionId, hostId, githubHost, login } = key.reader;
  return JSON.stringify([namespace, key.pr, sessionId, hostId, githubHost, login]);
}

/** Delete the whole database; it completes once every tab's connection has closed. */
export function deletePullRequestMetadataDatabase(): Promise<void> {
  if (!globalThis.indexedDB) return Promise.resolve();
  return new Promise((resolve) => {
    const request = indexedDB.deleteDatabase(PULL_REQUEST_METADATA_DATABASE);
    request.onsuccess = () => resolve();
    request.onerror = () => resolve();
  });
}

function openDatabase(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(PULL_REQUEST_METADATA_DATABASE, 1);
    request.onupgradeneeded = () => {
      const entries = request.result.createObjectStore(ENTRIES, { keyPath: "id" });
      entries.createIndex("namespace", "namespace", { unique: false });
      entries.createIndex("lastUsedAt", "lastUsedAt", { unique: false });
      request.result.createObjectStore(NAMESPACES, { keyPath: "namespace" });
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error ?? new Error("Could not open the catalog"));
  });
}

function newGeneration(): string {
  return globalThis.crypto.randomUUID();
}

function validEffectiveReaders(value: unknown): Record<string, EffectiveReader> {
  const readers: Record<string, EffectiveReader> = {};
  if (typeof value !== "object" || value === null) return readers;
  for (const [key, reader] of Object.entries(value as Record<string, unknown>)) {
    const candidate = reader as Partial<EffectiveReader> | null;
    if (
      candidate &&
      validLogin(candidate.login) &&
      typeof candidate.hostId === "string" &&
      typeof candidate.readAt === "number" &&
      Number.isFinite(candidate.readAt)
    )
      readers[key] = { login: candidate.login, hostId: candidate.hostId, readAt: candidate.readAt };
  }
  return readers;
}

/** The session hosts `value` holds that are well formed. */
export function validSessionHosts(value: unknown): Record<string, SessionHost> {
  const hosts: Record<string, SessionHost> = {};
  if (typeof value !== "object" || value === null) return hosts;
  for (const [sessionId, host] of Object.entries(value as Record<string, unknown>)) {
    const candidate = host as Partial<SessionHost> | null;
    if (
      candidate &&
      typeof candidate.hostId === "string" &&
      typeof candidate.movedAt === "number" &&
      Number.isFinite(candidate.movedAt)
    )
      hosts[sessionId] = { hostId: candidate.hostId, movedAt: candidate.movedAt };
  }
  return hosts;
}

/** Merge `incoming` into `into`: per session, the host it moved to last. */
export function mergeSessionHosts(
  into: Readonly<Record<string, SessionHost>>,
  incoming: Readonly<Record<string, SessionHost>>,
): Record<string, SessionHost> {
  const merged = { ...into };
  for (const [sessionId, host] of Object.entries(incoming)) {
    const known = merged[sessionId];
    if (!known || host.movedAt > known.movedAt) merged[sessionId] = host;
  }
  return merged;
}

/**
 * Merge `incoming` into `into`: per repository, the newer answer's reader, compared only within
 * the session's current host. Each host stamps on its own clock, so an old host's later
 * `read_at` says nothing, and its readers are dropped.
 */
export function mergeEffectiveReaders(
  into: Readonly<Record<string, EffectiveReader>>,
  incoming: Readonly<Record<string, EffectiveReader>>,
  sessionHosts: Readonly<Record<string, SessionHost>> = {},
): Record<string, EffectiveReader> {
  const merged: Record<string, EffectiveReader> = {};
  const current = (key: string, reader: EffectiveReader) => {
    const [sessionId] = JSON.parse(key) as [string];
    const host = sessionHosts[sessionId];
    return !host || host.hostId === reader.hostId;
  };
  for (const [key, reader] of Object.entries(into)) if (current(key, reader)) merged[key] = reader;
  for (const [key, reader] of Object.entries(incoming)) {
    if (!current(key, reader)) continue;
    const known = merged[key];
    if (!known || known.hostId !== reader.hostId || reader.readAt > known.readAt)
      merged[key] = reader;
  }
  return merged;
}

export interface LoadedNamespace {
  generation: string;
  effectiveReaders: Record<string, EffectiveReader>;
  sessionHosts: Record<string, SessionHost>;
  entries: CatalogEntry[];
}

export interface FlushRequest {
  generation: string;
  upserts: readonly CatalogEntry[];
  deletes: readonly CatalogKey[];
  effectiveReaders: Readonly<Record<string, EffectiveReader>>;
  sessionHosts: Readonly<Record<string, SessionHost>>;
  /** Re-read inside the transaction: a flag that turned off writes nothing. */
  enabled: () => boolean;
}

export type FlushResult =
  | {
      status: "committed";
      entries: CatalogEntry[];
      effectiveReaders: Record<string, EffectiveReader>;
      sessionHosts: Record<string, SessionHost>;
    }
  | { status: "revoked" }
  | { status: "disabled" };

export class PullRequestMetadataStore {
  private closed = false;
  private readonly database: IDBDatabase;
  readonly namespace: Namespace;

  private constructor(database: IDBDatabase, namespace: Namespace) {
    this.database = database;
    this.namespace = namespace;
  }

  /**
   * Open the database for `namespace`. Another tab deleting it, as the flag's cleanup does,
   * closes this connection at once and calls `onClose`, so the delete never waits on it.
   */
  static async open(namespace: Namespace, onClose: () => void): Promise<PullRequestMetadataStore> {
    const database = await openDatabase();
    const store = new PullRequestMetadataStore(database, namespace);
    database.onversionchange = () => {
      store.close();
      onClose();
    };
    database.onclose = () => {
      store.closed = true;
      onClose();
    };
    return store;
  }

  get isClosed(): boolean {
    return this.closed;
  }

  close(): void {
    if (this.closed) return;
    this.closed = true;
    this.database.close();
  }

  private transaction(): IDBTransaction {
    return this.database.transaction([ENTRIES, NAMESPACES], "readwrite");
  }

  /**
   * Load the namespace, creating it with a new generation if it's new. In the same
   * transaction, delete every other viewer's namespace on this server, and every record that
   * isn't one the catalog could have written.
   */
  async load(): Promise<LoadedNamespace> {
    const transaction = this.transaction();
    const done = transactionDone(transaction);
    const entries = transaction.objectStore(ENTRIES);
    const namespaces = transaction.objectStore(NAMESPACES);
    const all = (await requestResult(namespaces.getAll())) as StoredNamespace[];
    const others = all.filter(
      (other) => other.scope === this.namespace.scope && other.userId !== this.namespace.userId,
    );
    await Promise.all(others.map((other) => this.deleteNamespace(entries, other.namespace)));
    for (const other of others) namespaces.delete(other.namespace);
    let record = all.find((candidate) => candidate.namespace === this.namespace.id);
    if (!record || record.revokedAt !== undefined) {
      record = {
        namespace: this.namespace.id,
        scope: this.namespace.scope,
        userId: this.namespace.userId,
        generation: newGeneration(),
        effectiveReaders: {},
      };
      namespaces.put(record);
    }
    const stored = (await requestResult(
      entries.index("namespace").getAll(this.namespace.id),
    )) as StoredEntry[];
    const loaded: CatalogEntry[] = [];
    for (const item of stored) {
      const entry = parseStoredEntry(item.entry);
      if (entry && item.id === entryId(this.namespace.id, entry.key)) loaded.push(entry);
      else entries.delete(item.id);
    }
    await done;
    return {
      generation: record.generation,
      effectiveReaders: validEffectiveReaders(record.effectiveReaders),
      sessionHosts: validSessionHosts(record.sessionHosts),
      entries: loaded,
    };
  }

  private async deleteNamespace(entries: IDBObjectStore, namespace: string): Promise<void> {
    const ids = await requestResult(entries.index("namespace").getAllKeys(namespace));
    for (const id of ids) entries.delete(id);
  }

  /**
   * Write one tab's pending changes in one transaction: refused when another tab revoked the
   * namespace or the flag turned off, each entry merged with the stored one, then the caps.
   */
  async flush(request: FlushRequest): Promise<FlushResult> {
    const transaction = this.transaction();
    const done = transactionDone(transaction);
    const entries = transaction.objectStore(ENTRIES);
    const namespaces = transaction.objectStore(NAMESPACES);
    const record = (await requestResult(namespaces.get(this.namespace.id))) as
      StoredNamespace | undefined;
    const refuse = (status: "revoked" | "disabled"): Promise<FlushResult> => {
      transaction.abort();
      return done.then(
        () => ({ status }),
        () => ({ status }),
      );
    };
    if (!record || record.generation !== request.generation || record.revokedAt !== undefined)
      return refuse("revoked");
    if (!request.enabled()) return refuse("disabled");
    const ids = request.upserts.map((entry) => entryId(this.namespace.id, entry.key));
    const storedEntries = (await Promise.all(ids.map((id) => requestResult(entries.get(id))))) as (
      StoredEntry | undefined
    )[];
    const written: CatalogEntry[] = [];
    for (const [index, entry] of request.upserts.entries()) {
      const id = ids[index];
      const stored = storedEntries[index];
      const theirs = stored ? parseStoredEntry(stored.entry) : null;
      const merged = theirs ? mergeEntries(theirs, entry) : entry;
      const size = JSON.stringify(merged).length;
      // An entry too large to keep isn't kept; memory still holds it.
      if (size > MAX_ENTRY_BYTES) entries.delete(id);
      else
        entries.put({
          id,
          namespace: this.namespace.id,
          lastUsedAt: merged.lastUsedAt,
          size,
          entry: merged,
        } satisfies StoredEntry);
      written.push(merged);
    }
    for (const key of request.deletes) entries.delete(entryId(this.namespace.id, key));
    record.sessionHosts = mergeSessionHosts(
      validSessionHosts(record.sessionHosts),
      request.sessionHosts,
    );
    record.effectiveReaders = mergeEffectiveReaders(
      validEffectiveReaders(record.effectiveReaders),
      request.effectiveReaders,
      record.sessionHosts,
    );
    namespaces.put(record);
    await this.evict(entries);
    await done;
    return {
      status: "committed",
      entries: written,
      effectiveReaders: record.effectiveReaders,
      sessionHosts: record.sessionHosts,
    };
  }

  /** Evict the least recently used entries to below 90% of a cap the namespace is over. */
  private async evict(entries: IDBObjectStore): Promise<void> {
    const stored = (await requestResult(
      entries.index("namespace").getAll(this.namespace.id),
    )) as StoredEntry[];
    let count = stored.length;
    let bytes = stored.reduce((total, item) => total + item.size, 0);
    if (count <= MAX_STORED_ENTRIES && bytes <= MAX_NAMESPACE_BYTES) return;
    stored.sort((left, right) => left.lastUsedAt - right.lastUsedAt);
    for (const item of stored) {
      if (count <= MAX_STORED_ENTRIES * EVICT_TO && bytes <= MAX_NAMESPACE_BYTES * EVICT_TO) break;
      entries.delete(item.id);
      count -= 1;
      bytes -= item.size;
    }
  }

  /** The stored entries for `ids` and the namespace's readers, as another tab flushed them. */
  async read(ids: readonly string[]): Promise<{
    entries: Map<string, CatalogEntry>;
    effectiveReaders: Record<string, EffectiveReader>;
    sessionHosts: Record<string, SessionHost>;
  }> {
    const transaction = this.database.transaction([ENTRIES, NAMESPACES], "readonly");
    const done = transactionDone(transaction);
    const found = new Map<string, CatalogEntry>();
    const stored = (await Promise.all(
      ids.map((id) => requestResult(transaction.objectStore(ENTRIES).get(id))),
    )) as (StoredEntry | undefined)[];
    for (const [index, item] of stored.entries()) {
      const entry = item ? parseStoredEntry(item.entry) : null;
      if (entry) found.set(ids[index], entry);
    }
    const record = (await requestResult(
      transaction.objectStore(NAMESPACES).get(this.namespace.id),
    )) as StoredNamespace | undefined;
    await done;
    return {
      entries: found,
      effectiveReaders: validEffectiveReaders(record?.effectiveReaders),
      sessionHosts: validSessionHosts(record?.sessionHosts),
    };
  }

  /**
   * Count a call about to be sent for `readerKey`, unless `cap` calls went in the last
   * `windowMs`: in one transaction, so every tab and a new leader share the same window.
   *
   * @returns Whether the call may go now.
   */
  async reserveCall(
    readerKey: string,
    now: number,
    cap: number,
    windowMs: number,
  ): Promise<boolean> {
    const transaction = this.database.transaction([NAMESPACES], "readwrite");
    const done = transactionDone(transaction);
    const namespaces = transaction.objectStore(NAMESPACES);
    const record = (await requestResult(namespaces.get(this.namespace.id))) as
      StoredNamespace | undefined;
    if (!record || record.revokedAt !== undefined) {
      transaction.abort();
      await done.catch(() => {});
      return false;
    }
    const windows: Record<string, number[]> = {};
    // Keep only the last minute of every reader's sends, and only well-formed times.
    for (const [key, times] of Object.entries(record.rateWindow ?? {})) {
      const recent = Array.isArray(times)
        ? times.filter((time) => typeof time === "number" && now - time < windowMs)
        : [];
      if (recent.length) windows[key] = recent;
    }
    const sent = windows[readerKey] ?? [];
    const allowed = sent.length < cap;
    if (allowed) windows[readerKey] = [...sent, now];
    namespaces.put({ ...record, rateWindow: windows } satisfies StoredNamespace);
    await done;
    return allowed;
  }

  /** Give back the call `reserveCall` counted for `readerKey` at `at`, which won't go. */
  async releaseCall(readerKey: string, at: number): Promise<void> {
    const transaction = this.database.transaction([NAMESPACES], "readwrite");
    const done = transactionDone(transaction);
    const namespaces = transaction.objectStore(NAMESPACES);
    const record = (await requestResult(namespaces.get(this.namespace.id))) as
      StoredNamespace | undefined;
    const times = record?.rateWindow?.[readerKey];
    const index = Array.isArray(times) ? times.indexOf(at) : -1;
    if (!record || !times || index < 0) {
      transaction.abort();
      await done.catch(() => {});
      return;
    }
    const rateWindow = { ...record.rateWindow, [readerKey]: times.toSpliced(index, 1) };
    namespaces.put({ ...record, rateWindow } satisfies StoredNamespace);
    await done;
  }

  /**
   * Sign-out: delete the namespace's entries and give it a new generation, so a tab still
   * holding the old one can't write it again.
   */
  async revoke(now: number): Promise<void> {
    const transaction = this.transaction();
    const done = transactionDone(transaction);
    const namespaces = transaction.objectStore(NAMESPACES);
    await this.deleteNamespace(transaction.objectStore(ENTRIES), this.namespace.id);
    const record = (await requestResult(namespaces.get(this.namespace.id))) as
      StoredNamespace | undefined;
    namespaces.put({
      ...record,
      namespace: this.namespace.id,
      scope: this.namespace.scope,
      userId: this.namespace.userId,
      effectiveReaders: {},
      sessionHosts: {},
      generation: newGeneration(),
      revokedAt: now,
    } satisfies StoredNamespace);
    await done;
  }
}
