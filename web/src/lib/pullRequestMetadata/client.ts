// The pull request metadata catalog of one tab: entries per pull request and reader, merged on
// the host's `read_at` clock, kept in IndexedDB per server and viewer, and shared with other tabs.

import { parseCodeHostPullRequestUrl } from "@/lib/codeHosts";
import { pullRequestKey } from "@/lib/pullRequestReference";

import {
  applyMissing,
  applyNotModified,
  applyRead,
  applyWrite,
  clearStamps,
  emptyEntry,
  mergeEntries,
  type Identity,
  type ReadAnswer,
} from "./merge";
import { entryId, mergeEffectiveReaders, PullRequestMetadataStore, type Namespace } from "./store";
import type {
  CatalogEntry,
  CatalogKey,
  CatalogReader,
  EffectiveReader,
  GroupValidators,
  PullRequestMetadata,
  SessionHost,
} from "./types";

export const PULL_REQUEST_METADATA_CHANNEL = "omnigent-pr-metadata";
export const MAX_MEMORY_ENTRIES = 2000;
export const FLUSH_DELAY_MS = 250;
/** An optimistic value outliving its mutation this long is dropped, so none sticks. */
export const OPTIMISTIC_TIMEOUT_MS = 60_000;

export interface OptimisticHandle {
  /** The mutation's answer was recorded: drop the overlay. */
  settle: () => void;
  /** The mutation failed: drop the overlay, showing what the entry held before. */
  rollBack: () => void;
}

export interface PullRequestMetadataClientOptions {
  /** Where to keep entries on this device, or null to keep them in memory only. */
  namespace: Namespace | null;
  /** The flag, re-read before every flush. */
  enabled: () => boolean;
  /** The flag turned off during a flush: the caller closes the client and deletes the data. */
  onDisabled?: () => void;
  now?: () => number;
  flushDelayMs?: number;
  maxMemoryEntries?: number;
}

type ChannelMessage =
  | { type: "flushed"; namespace: string; generation: string; ids: string[]; deleted: string[] }
  | { type: "revoked"; namespace: string };

interface Overlay {
  id: number;
  data: Partial<PullRequestMetadata>;
  timer: ReturnType<typeof setTimeout>;
}

function targetKey(sessionId: string, githubHost: string, pr: string): string {
  return JSON.stringify([sessionId, githubHost.toLowerCase(), pr]);
}

function memoryKey(key: CatalogKey): string {
  const { sessionId, hostId, githubHost, login } = key.reader;
  return JSON.stringify([key.pr, sessionId, hostId, githubHost, login]);
}

/** Effective readers are per session, GitHub host and repository. */
function repositoryKey(reader: CatalogReader, repository: string): string {
  return JSON.stringify([
    reader.sessionId,
    reader.githubHost.toLowerCase(),
    repository.toLowerCase(),
  ]);
}

function sameReader(left: CatalogReader, right: CatalogReader): boolean {
  return (
    left.sessionId === right.sessionId &&
    left.hostId === right.hostId &&
    left.githubHost === right.githubHost &&
    left.login === right.login
  );
}

export class PullRequestMetadataClient {
  private readonly entries = new Map<string, CatalogEntry>();
  private readonly views = new Map<string, CatalogEntry>();
  private readonly effective = new Map<string, EffectiveReader>();
  /**
   * By session: the host its answers come from now, kept on the device and merged across tabs,
   * so a host it moved away from can't come back after a reload or in another tab.
   */
  private readonly sessionHosts = new Map<string, SessionHost>();
  private sessionHostsChanged = false;
  private readonly overlays = new Map<string, Overlay[]>();
  private readonly listeners = new Map<string, Set<() => void>>();
  /** By session, GitHub host and pull request: listeners to whatever reader holds it. */
  private readonly targetListeners = new Map<string, Set<() => void>>();
  private readonly pendingUpserts = new Set<string>();
  private readonly pendingDeletes = new Map<string, CatalogKey>();
  private readonly now: () => number;
  private store: PullRequestMetadataStore | null = null;
  private generation: string | null = null;
  private channel: BroadcastChannel | null = null;
  private flushTimer: ReturnType<typeof setTimeout> | null = null;
  private flushing: Promise<void> = Promise.resolve();
  private closed = false;
  /** Nothing is written to the device: no namespace, or another tab deleted or revoked it. */
  private memoryOnly: boolean;
  private nextOverlay = 1;
  /** Settles once the namespace has loaded, or at once when nothing is kept on this device. */
  readonly ready: Promise<void>;

  private readonly options: PullRequestMetadataClientOptions;

  constructor(options: PullRequestMetadataClientOptions) {
    this.options = options;
    this.memoryOnly = options.namespace === null;
    this.now = options.now ?? Date.now;
    this.ready = options.namespace ? this.start(options.namespace) : Promise.resolve();
  }

  private async start(namespace: Namespace): Promise<void> {
    try {
      const store = await PullRequestMetadataStore.open(namespace, () => this.stopPersisting());
      if (this.closed) {
        store.close();
        return;
      }
      const loaded = await store.load();
      if (this.closed || store.isClosed) return;
      this.store = store;
      this.generation = loaded.generation;
      this.adoptSessionHosts(loaded.sessionHosts);
      this.adoptReaders(loaded.effectiveReaders);
      for (const entry of loaded.entries) this.adopt(entry);
      if (typeof window !== "undefined") window.addEventListener("pagehide", this.onPageHide);
      if (typeof BroadcastChannel !== "undefined") {
        this.channel = new BroadcastChannel(PULL_REQUEST_METADATA_CHANNEL);
        this.channel.onmessage = (event: MessageEvent<ChannelMessage>) =>
          void this.receive(event.data);
      }
      this.scheduleFlush();
    } catch {
      // IndexedDB is unavailable or refused: the catalog keeps memory only.
      this.stopPersisting();
    }
  }

  private readonly onPageHide = (): void => void this.flush();

  /** Keep memory only from now on: another tab deleted or revoked the database. */
  private stopPersisting(): void {
    if (typeof window !== "undefined") window.removeEventListener("pagehide", this.onPageHide);
    this.memoryOnly = true;
    this.store?.close();
    this.store = null;
    this.channel?.close();
    this.channel = null;
    this.pendingUpserts.clear();
    this.pendingDeletes.clear();
  }

  get persisting(): boolean {
    return this.store !== null;
  }

  /** The entry the reader holds, or nothing if it has none or isn't the repository's reader. */
  get(key: CatalogKey): CatalogEntry | undefined {
    const id = memoryKey(key);
    const entry = this.entries.get(id);
    if (!entry || !this.isEffective(key.reader, entry.data.repository)) return undefined;
    entry.lastUsedAt = this.now();
    let view = this.views.get(id);
    if (!view) {
      view = { ...entry, data: { ...entry.data } };
      for (const overlay of this.overlays.get(id) ?? []) Object.assign(view.data, overlay.data);
      this.views.set(id, view);
    }
    return view;
  }

  /**
   * The entry a session's host holds for `url`, as the repository's effective reader, or
   * nothing when no reader has answered for it.
   */
  lookup(sessionId: string, githubHost: string, url: string): CatalogEntry | undefined {
    const parsed = parseCodeHostPullRequestUrl(url, [githubHost]);
    if (!parsed) return undefined;
    const probe: CatalogReader = { sessionId, githubHost, hostId: "", login: "" };
    const effective = this.effective.get(repositoryKey(probe, parsed.repository));
    if (!effective) return undefined;
    return this.get({
      pr: pullRequestKey(parsed.url),
      reader: { sessionId, githubHost, hostId: effective.hostId, login: effective.login },
    });
  }

  /** The login answering for a session's repository now, if any answered. */
  effectiveReader(
    sessionId: string,
    githubHost: string,
    repository: string,
  ): EffectiveReader | undefined {
    return this.effective.get(
      repositoryKey({ sessionId, githubHost, hostId: "", login: "" }, repository),
    );
  }

  /**
   * A host's clock stepped back: its readers' entries keep their values but lose their stamps
   * and ETags, so the next answer replaces them and reads every group in full.
   */
  clearStamps(sessionId: string, hostId: string): void {
    for (const [id, entry] of this.entries) {
      const reader = entry.key.reader;
      if (reader.sessionId !== sessionId || reader.hostId !== hostId) continue;
      const draft = structuredClone(entry);
      clearStamps(draft);
      this.entries.set(id, draft);
      this.pendingUpserts.add(id);
      this.changed(id);
    }
    for (const [key, effective] of this.effective) {
      const [owner] = JSON.parse(key) as [string];
      if (owner === sessionId && effective.hostId === hostId)
        this.effective.set(key, { ...effective, readAt: 0 });
    }
    this.scheduleFlush();
  }

  /** The device store, for the scheduler's rate window; null while memory only. */
  get persistentStore(): PullRequestMetadataStore | null {
    return this.store;
  }

  /** The namespace this client keeps, or null for memory only. */
  get namespace(): Namespace | null {
    return this.options.namespace;
  }

  /**
   * Hear every change to the pull request `url` on a session's GitHub host, whichever reader
   * holds it: a surface that names no login reads it with {@link lookup}.
   */
  subscribeTarget(
    sessionId: string,
    githubHost: string,
    url: string,
    listener: () => void,
  ): () => void {
    const key = targetKey(sessionId, githubHost, pullRequestKey(url));
    let set = this.targetListeners.get(key);
    if (!set) this.targetListeners.set(key, (set = new Set()));
    set.add(listener);
    return () => {
      set.delete(listener);
      if (set.size === 0) this.targetListeners.delete(key);
    };
  }

  subscribe(key: CatalogKey, listener: () => void): () => void {
    const id = memoryKey(key);
    let set = this.listeners.get(id);
    if (!set) this.listeners.set(id, (set = new Set()));
    set.add(listener);
    return () => {
      set.delete(listener);
      if (set.size === 0) this.listeners.delete(id);
    };
  }

  /** Record a read's answer for the pull request `url`, as `reader` read it. */
  recordRead(reader: CatalogReader, url: string, answer: ReadAnswer): void {
    this.update(reader, url, answer.readAt, answer.sentAt, (entry) => applyRead(entry, answer));
  }

  /** Record a `304` for the ETags `sent`, which confirms only the values they came with. */
  recordNotModified(
    reader: CatalogReader,
    url: string,
    sent: GroupValidators,
    readAt: number,
    sentAt?: number,
  ): void {
    this.update(
      reader,
      url,
      readAt,
      sentAt,
      (entry) => applyNotModified(entry, sent, readAt),
      false,
    );
  }

  /** GitHub says the pull request doesn't exist for this reader, or SSO hides it. */
  recordMissing(reader: CatalogReader, url: string, readAt: number, sentAt?: number): void {
    this.update(reader, url, readAt, sentAt, (entry) => applyMissing(entry, readAt));
  }

  /**
   * The only way a mutation writes the catalog: the fields its answer reports, as the login
   * it made the change as, held until a read with a later `read_at`.
   */
  recordMutationAnswer(
    reader: CatalogReader,
    url: string,
    fields: Partial<PullRequestMetadata>,
    readAt: number,
    sentAt?: number,
  ): void {
    this.update(reader, url, readAt, sentAt, (entry) => applyWrite(entry, fields, readAt));
  }

  /** Show `fields` above the entry until the mutation settles; never kept or shared. */
  applyOptimistic(
    reader: CatalogReader,
    url: string,
    fields: Partial<PullRequestMetadata>,
  ): OptimisticHandle {
    const pr = pullRequestKey(url);
    const id = memoryKey({ pr, reader });
    const overlayId = this.nextOverlay++;
    const remove = () => {
      const list = this.overlays.get(id) ?? [];
      const overlay = list.find((candidate) => candidate.id === overlayId);
      if (!overlay) return;
      clearTimeout(overlay.timer);
      const rest = list.filter((candidate) => candidate.id !== overlayId);
      if (rest.length) this.overlays.set(id, rest);
      else this.overlays.delete(id);
      this.changed(id);
    };
    const timer = setTimeout(remove, OPTIMISTIC_TIMEOUT_MS);
    this.overlays.set(id, [
      ...(this.overlays.get(id) ?? []),
      { id: overlayId, data: { ...fields }, timer },
    ]);
    this.changed(id);
    return { settle: remove, rollBack: remove };
  }

  /** Drop one reader's entries, or a whole session's, here and on this device. */
  forget(target: CatalogReader | { sessionId: string }): void {
    const matches = (reader: CatalogReader) =>
      "login" in target ? sameReader(reader, target) : reader.sessionId === target.sessionId;
    for (const [id, entry] of this.entries) {
      if (matches(entry.key.reader)) this.drop(id, entry);
    }
    for (const [key, reader] of this.effective) {
      const [sessionId] = JSON.parse(key) as [string];
      if (
        "login" in target
          ? sessionId === target.sessionId && reader.login === target.login
          : sessionId === target.sessionId
      )
        this.effective.delete(key);
    }
    this.scheduleFlush();
  }

  /**
   * The account a host reads `repository` as was switched: drop what any account read there on
   * `hostId`, or on every host when it isn't known, here and on this device.
   */
  forgetRepository(githubHost: string, repository: string, hostId: string | null): void {
    const sameRepository = (host: string, name: string) =>
      host.toLowerCase() === githubHost.toLowerCase() &&
      name.toLowerCase() === repository.toLowerCase();
    for (const [id, entry] of this.entries) {
      const reader = entry.key.reader;
      if (!sameRepository(reader.githubHost, entry.data.repository)) continue;
      if (hostId === null || reader.hostId === hostId) this.drop(id, entry);
    }
    for (const [key, reader] of this.effective) {
      const [, host, name] = JSON.parse(key) as [string, string, string];
      if (sameRepository(host, name) && (hostId === null || reader.hostId === hostId))
        this.effective.delete(key);
    }
    this.scheduleFlush();
  }

  /** Write pending changes now, as `pagehide` does; otherwise they're batched. */
  flush(): Promise<void> {
    if (this.flushTimer) {
      clearTimeout(this.flushTimer);
      this.flushTimer = null;
    }
    this.flushing = this.flushing.then(() => this.write());
    return this.flushing;
  }

  /** Stop everything: no more writes, messages or timers. Memory goes with it. */
  close(): void {
    this.closed = true;
    if (this.flushTimer) clearTimeout(this.flushTimer);
    this.flushTimer = null;
    for (const list of this.overlays.values())
      for (const overlay of list) clearTimeout(overlay.timer);
    this.overlays.clear();
    this.stopPersisting();
    this.entries.clear();
    this.views.clear();
    this.effective.clear();
    this.sessionHosts.clear();
  }

  /** Sign-out: delete this viewer's kept entries and tell the other tabs. */
  async revoke(): Promise<void> {
    const store = this.store;
    const namespace = this.options.namespace;
    if (store) await store.revoke(this.now());
    if (namespace) this.post({ type: "revoked", namespace: namespace.id });
    this.close();
  }

  private isEffective(reader: CatalogReader, repository: string): boolean {
    const effective = this.effective.get(repositoryKey(reader, repository));
    return !effective || (effective.login === reader.login && effective.hostId === reader.hostId);
  }

  /**
   * Note that `reader` answered for `repository` at `readAt`. A newer answer by another login
   * or host makes it the repository's reader, and the old one's entries go at once; an older
   * one from a reader that isn't effective is refused.
   */
  /**
   * Note that `reader` answered for `repository` at `readAt`, for a call sent at `sentAt`.
   *
   * Another host moves the session there only for a call sent after the last move: an answer
   * to one sent before it is late, and refused, however its host's clock reads. So a session
   * can move back to a host it left. Within one host, a newer answer by another login makes it
   * the repository's reader and the old one's entries go at once; an older one is refused.
   */
  private noteReader(
    reader: CatalogReader,
    repository: string,
    readAt: number,
    sentAt?: number,
  ): boolean {
    const host = this.sessionHosts.get(reader.sessionId);
    if (!host) {
      this.setSessionHost(reader.sessionId, { hostId: reader.hostId, movedAt: sentAt ?? 0 });
    } else if (host.hostId !== reader.hostId) {
      if (sentAt === undefined || sentAt <= host.movedAt) return false;
      this.moveSession(reader.sessionId, { hostId: reader.hostId, movedAt: sentAt });
    }
    const key = repositoryKey(reader, repository);
    const current = this.effective.get(key);
    const same = current && current.login === reader.login && current.hostId === reader.hostId;
    if (current && !same && readAt <= current.readAt) return false;
    if (!current || readAt > current.readAt) {
      this.effective.set(key, { login: reader.login, hostId: reader.hostId, readAt });
      if (current && !same) this.dropOthers(reader, repository);
    }
    return true;
  }

  private setSessionHost(sessionId: string, host: SessionHost): void {
    this.sessionHosts.set(sessionId, host);
    if (!this.memoryOnly) this.sessionHostsChanged = true;
  }

  /** The session's answers now come from `host`: every other host's readers and entries go. */
  private moveSession(sessionId: string, host: SessionHost): void {
    this.setSessionHost(sessionId, host);
    for (const [id, entry] of this.entries) {
      const reader = entry.key.reader;
      if (reader.sessionId === sessionId && reader.hostId !== host.hostId) this.drop(id, entry);
    }
    for (const [key, effective] of this.effective) {
      const [owner] = JSON.parse(key) as [string];
      if (owner === sessionId && effective.hostId !== host.hostId) this.effective.delete(key);
    }
  }

  /** Take the session hosts another tab or a reload kept: per session, the latest move. */
  private adoptSessionHosts(hosts: Readonly<Record<string, SessionHost>>): void {
    for (const [sessionId, host] of Object.entries(hosts)) {
      const known = this.sessionHosts.get(sessionId);
      if (known && known.movedAt >= host.movedAt) continue;
      this.sessionHosts.set(sessionId, host);
      if (!known || known.hostId !== host.hostId) this.moveSession(sessionId, host);
    }
  }

  /** Drop the entries a new reader of a repository replaces: its other logins'. */
  private dropOthers(reader: CatalogReader, repository: string): void {
    for (const [id, entry] of this.entries) {
      const other = entry.key.reader;
      if (other.sessionId !== reader.sessionId || sameReader(other, reader)) continue;
      const sameRepository =
        other.githubHost.toLowerCase() === reader.githubHost.toLowerCase() &&
        entry.data.repository.toLowerCase() === repository.toLowerCase();
      if (sameRepository) this.drop(id, entry);
    }
  }

  private identity(reader: CatalogReader, url: string): Identity | null {
    const parsed = parseCodeHostPullRequestUrl(url, [reader.githubHost]);
    // An answer is about a pull request on the reader's own GitHub host, or about nothing.
    if (!parsed || parsed.provider !== "github") return null;
    if (parsed.host !== reader.githubHost.toLowerCase()) return null;
    return { url: parsed.url, repository: parsed.repository, number: parsed.number };
  }

  private update(
    reader: CatalogReader,
    url: string,
    readAt: number,
    sentAt: number | undefined,
    apply: (entry: CatalogEntry) => boolean,
    create = true,
  ): void {
    if (this.closed) return;
    const identity = this.identity(reader, url);
    if (!identity || !this.noteReader(reader, identity.repository, readAt, sentAt)) return;
    const key: CatalogKey = { pr: pullRequestKey(identity.url), reader };
    const id = memoryKey(key);
    let entry = this.entries.get(id);
    if (!entry) {
      if (!create) return;
      entry = emptyEntry(key, identity, this.now());
    }
    const draft = structuredClone(entry);
    if (!apply(draft)) {
      this.scheduleFlush();
      return;
    }
    draft.lastUsedAt = this.now();
    this.entries.set(id, draft);
    this.pendingDeletes.delete(id);
    if (!this.memoryOnly) this.pendingUpserts.add(id);
    this.evictMemory();
    this.changed(id);
    this.scheduleFlush();
  }

  private drop(id: string, entry: CatalogEntry): void {
    this.entries.delete(id);
    this.pendingUpserts.delete(id);
    if (!this.memoryOnly) this.pendingDeletes.set(id, entry.key);
    this.changed(id);
  }

  private adopt(entry: CatalogEntry): void {
    const id = memoryKey(entry.key);
    const mine = this.entries.get(id);
    this.entries.set(id, mine ? mergeEntries(entry, mine) : entry);
    this.changed(id);
  }

  private adoptReaders(readers: Readonly<Record<string, EffectiveReader>>): void {
    const hosts = Object.fromEntries(this.sessionHosts);
    const merged = mergeEffectiveReaders(Object.fromEntries(this.effective), readers, hosts);
    for (const [key, reader] of Object.entries(merged)) {
      const current = this.effective.get(key);
      if (current && current.hostId === reader.hostId && current.readAt >= reader.readAt) continue;
      this.effective.set(key, reader);
      const [sessionId, githubHost, repository] = JSON.parse(key) as [string, string, string];
      this.dropOthers(
        { sessionId, githubHost, hostId: reader.hostId, login: reader.login },
        repository,
      );
    }
  }

  /** Keep at most the memory cap, dropping the least recently used entry nobody watches. */
  private evictMemory(): void {
    const max = this.options.maxMemoryEntries ?? MAX_MEMORY_ENTRIES;
    if (this.entries.size <= max) return;
    // An entry still to be written stays until its flush, or the write would be lost.
    const watched = (id: string) => {
      const [pr, sessionId, , githubHost] = JSON.parse(id) as [string, string, string, string];
      return (
        this.listeners.has(id) || this.targetListeners.has(targetKey(sessionId, githubHost, pr))
      );
    };
    const idle = [...this.entries].filter(([id]) => !watched(id) && !this.pendingUpserts.has(id));
    idle.sort(([, left], [, right]) => left.lastUsedAt - right.lastUsedAt);
    for (const [id] of idle.slice(0, this.entries.size - max)) {
      this.entries.delete(id);
      this.views.delete(id);
    }
  }

  private changed(id: string): void {
    this.views.delete(id);
    for (const listener of this.listeners.get(id) ?? []) listener();
    const [pr, sessionId, , githubHost] = JSON.parse(id) as [string, string, string, string];
    for (const listener of this.targetListeners.get(targetKey(sessionId, githubHost, pr)) ?? [])
      listener();
  }

  private scheduleFlush(): void {
    if (!this.store || this.flushTimer || this.closed) return;
    if (
      this.pendingUpserts.size === 0 &&
      this.pendingDeletes.size === 0 &&
      !this.sessionHostsChanged
    )
      return;
    this.flushTimer = setTimeout(
      () => void this.flush(),
      this.options.flushDelayMs ?? FLUSH_DELAY_MS,
    );
  }

  private async write(): Promise<void> {
    const store = this.store;
    const generation = this.generation;
    const nothing =
      this.pendingUpserts.size === 0 && this.pendingDeletes.size === 0 && !this.sessionHostsChanged;
    if (!store || !generation || nothing) return;
    this.sessionHostsChanged = false;
    const upserts = [...this.pendingUpserts].flatMap((id) => this.entries.get(id) ?? []);
    const deletes = [...this.pendingDeletes.values()];
    this.pendingUpserts.clear();
    this.pendingDeletes.clear();
    let result;
    try {
      result = await store.flush({
        generation,
        upserts,
        deletes,
        effectiveReaders: Object.fromEntries(this.effective),
        sessionHosts: Object.fromEntries(this.sessionHosts),
        enabled: this.options.enabled,
      });
    } catch {
      this.stopPersisting();
      return;
    }
    if (result.status === "revoked") {
      // Another tab signed out: this tab's writes and memory go, and nothing is kept again.
      this.close();
      return;
    }
    if (result.status === "disabled") {
      this.options.onDisabled?.();
      this.close();
      return;
    }
    for (const entry of result.entries) {
      const id = memoryKey(entry.key);
      if (this.entries.has(id) && !this.pendingUpserts.has(id)) {
        this.entries.set(id, entry);
        this.changed(id);
      }
    }
    this.adoptSessionHosts(result.sessionHosts);
    this.adoptReaders(result.effectiveReaders);
    const namespace = store.namespace.id;
    this.post({
      type: "flushed",
      namespace,
      generation,
      ids: upserts.map((entry) => entryId(namespace, entry.key)),
      deleted: deletes.map((key) => entryId(namespace, key)),
    });
  }

  private post(message: ChannelMessage): void {
    if (this.channel) {
      this.channel.postMessage(message);
    } else if (typeof BroadcastChannel !== "undefined" && message.type === "revoked") {
      const channel = new BroadcastChannel(PULL_REQUEST_METADATA_CHANNEL);
      channel.postMessage(message);
      channel.close();
    }
  }

  /** Another tab's flush: re-read those entries and merge them in under the same rule. */
  private async receive(message: ChannelMessage): Promise<void> {
    const namespace = this.options.namespace;
    if (!namespace || message.namespace !== namespace.id) return;
    if (message.type === "revoked") {
      this.close();
      return;
    }
    const store = this.store;
    if (!store || message.generation !== this.generation) return;
    const { entries, effectiveReaders, sessionHosts } = await store.read(message.ids);
    if (this.closed) return;
    this.adoptSessionHosts(sessionHosts);
    this.adoptReaders(effectiveReaders);
    for (const entry of entries.values()) {
      if (this.isEffective(entry.key.reader, entry.data.repository)) this.adopt(entry);
    }
    for (const id of message.deleted) {
      for (const [memory, entry] of this.entries) {
        if (entryId(namespace.id, entry.key) === id) {
          this.entries.delete(memory);
          this.changed(memory);
        }
      }
    }
  }
}
