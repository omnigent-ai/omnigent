// Shares one owner-routed update socket per Space; handles reconciliation, reconnects, and hidden parking.

import { resolveWebSocketUrl } from "@/lib/host";
import { nextReconnectDelay } from "@/lib/reconnectBackoff";

import { noteRoutingKey, spaceRoutingKey } from "../api/spaceApi";

/** One record a push frame names: its ID, its version, and whether it was deleted. */
export interface SpacePushEntry {
  id: string;
  version: string;
  deleted: boolean;
}

/** The changed collections of a push frame, each with the entries that changed in it. */
export type SpacePushChanges = Record<string, SpacePushEntry[]>;

/** A record's ID and version, as the snapshot names it. */
export interface SpacePushRecord {
  id: string;
  version: string;
}

/** Each subscribed collection's first records, in list order. */
export type SpacePushSnapshot = Record<string, SpacePushRecord[]>;

export type SpacePushFrame =
  /** `partial`: the frame reconciles only the collections it names; the others are unchanged. */
  | { kind: "snapshot"; collections: SpacePushSnapshot; partial?: boolean }
  | { kind: "changed"; scope: "shared" | "viewer"; changed: SpacePushChanges }
  | { kind: "revoked" }
  | { kind: "heartbeat" };

/** The socket surface the hub uses; a browser WebSocket satisfies it. */
export interface SpacePushSocket {
  onopen: ((event: unknown) => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
  onclose: ((event: { code: number; reason?: string }) => void) | null;
  onerror: ((event: unknown) => void) | null;
  send: (data: string) => void;
  close: (code?: number) => void;
}

export interface SpacePushSubscriber {
  /** A frame the server pushed, or a resync (`kind` "resync") after a revoked frame. */
  onFrame: (frame: SpacePushFrame | { kind: "resync" }) => void;
  /** Whether push is live for the space: true once a snapshot arrives, false once push ends. */
  onLive: (live: boolean) => void;
}

export interface SpacePushSubscription {
  /** Records that a frame watches `collection` with this list limit, so the stream covers it. */
  watchCollection: (collection: string, limit: number) => void;
  setHidden: (hidden: boolean) => void;
  release: () => void;
}

export const HEARTBEAT_DEAD_MS = 75_000;
export const PARK_AFTER_HIDDEN_MS = 5 * 60_000;
/**
 * The server closes a socket with 4409 when the space moved to another server process, or
 * when the socket reached its lifetime bound and must reconnect to be re-checked.
 */
export const SPACE_MOVED_CLOSE_CODE = 4409;
/**
 * The server closes a socket with 4412 when its subscribe named a revision that another
 * publication replaced, and names that revision as the close reason: push waits until a frame
 * subscribes with another revision.
 */
export const SPACE_REVISION_REPLACED_CLOSE_CODE = 4412;
/** A connection that stays up this long counts as healthy for the reconnect backoff. */
const HEALTHY_CONNECTION_MS = 5_000;
const MOVED_RETRY_MIN_MS = 200;
const MOVED_RETRY_JITTER_MS = 300;

/** Close codes that end push for the page: the feature is off, or the viewer may not read the space. */
const REFUSED_CLOSE_CODES = new Set([4404, 4403]);

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

function parseEntries(value: unknown): SpacePushEntry[] | null {
  if (!Array.isArray(value)) return null;
  const entries: SpacePushEntry[] = [];
  for (const entry of value) {
    if (!isRecord(entry) || typeof entry.id !== "string") return null;
    entries.push({
      id: entry.id,
      version: typeof entry.version === "string" ? entry.version : "",
      deleted: entry.deleted === true,
    });
  }
  return entries;
}

function parseChanges(value: unknown): SpacePushChanges | null {
  if (!isRecord(value)) return null;
  const changes: SpacePushChanges = {};
  for (const [collection, entries] of Object.entries(value)) {
    const parsed = parseEntries(entries);
    if (parsed === null) return null;
    changes[collection] = parsed;
  }
  return changes;
}

function parseSnapshot(value: unknown): SpacePushSnapshot | null {
  if (!isRecord(value)) return null;
  const snapshot: SpacePushSnapshot = {};
  for (const [collection, records] of Object.entries(value)) {
    if (!Array.isArray(records)) return null;
    const parsed: SpacePushRecord[] = [];
    for (const record of records) {
      if (
        !isRecord(record) ||
        typeof record.id !== "string" ||
        typeof record.version !== "string"
      ) {
        return null;
      }
      parsed.push({ id: record.id, version: record.version });
    }
    snapshot[collection] = parsed;
  }
  return snapshot;
}

/** Parses one text frame the server sent, or null for anything the contract does not name. */
export function parseSpacePushFrame(data: unknown): SpacePushFrame | null {
  if (typeof data !== "string") return null;
  let value: unknown;
  try {
    value = JSON.parse(data);
  } catch {
    return null;
  }
  if (!isRecord(value)) return null;
  switch (value.type) {
    case "heartbeat":
      return { kind: "heartbeat" };
    case "revoked":
      return { kind: "revoked" };
    case "snapshot": {
      const collections = parseSnapshot(value.collections);
      return collections === null
        ? null
        : { kind: "snapshot", collections, partial: value.partial === true };
    }
    case "changed": {
      const changed = parseChanges(value.changed);
      if (changed === null) return null;
      return {
        kind: "changed",
        scope: value.scope === "viewer" ? "viewer" : "shared",
        changed,
      };
    }
    default:
      return null;
  }
}

export interface SpacePushHubOptions {
  /** The socket's URL for a space and its owner key. */
  url?: (appId: string, routingKey: string) => string;
  /** Opens a socket to a URL. */
  open?: (url: string) => SpacePushSocket;
  /** The owner key a space routes to, or undefined when none is known. Defaults to the API layer's. */
  routingKeyOf?: (appId: string) => string | undefined;
}

interface Subscriber {
  readonly listener: SpacePushSubscriber;
  hidden: boolean;
}

interface Channel {
  readonly appId: string;
  routingKey: string;
  revisionId: string;
  readonly subscribers: Set<Subscriber>;
  /** The collections the frames watch, with their list limits, in the order they joined. */
  readonly collections: Map<string, number>;
  socket: SpacePushSocket | null;
  /** Whether the open socket has sent its subscribe, so a new watch can send an updated one. */
  subscribed: boolean;
  /** When the open socket subscribed, so a short-lived connection does not reset the backoff. */
  openedAt: number | null;
  live: boolean;
  failures: number;
  parked: boolean;
  /** Set for a refused space: no socket is opened again until the page reloads. */
  refused: boolean;
  /** A revision the server said was replaced: no socket is opened again while it is current. */
  replacedRevision: string | null;
  /** Set while the one prompt reconnect after a move is pending or in progress. */
  movedRetry: boolean;
  retryTimer: ReturnType<typeof setTimeout> | null;
  heartbeatTimer: ReturnType<typeof setTimeout> | null;
  parkTimer: ReturnType<typeof setTimeout> | null;
}

/** Holds the space update sockets of one page. */
export class SpacePushHub {
  private readonly channels = new Map<string, Channel>();
  /** Spaces push refused for this page, which stays refused until the page reloads. */
  private readonly refusedSpaces = new Set<string>();
  private readonly url: (appId: string, routingKey: string) => string;
  private readonly open: (url: string) => SpacePushSocket;
  private readonly routingKeyOf: (appId: string) => string | undefined;

  constructor(options: SpacePushHubOptions = {}) {
    this.url =
      options.url ??
      ((appId, routingKey) =>
        resolveWebSocketUrl(
          `/v1/spaces/${encodeURIComponent(appId)}/updates?omnigent_slice_key=${encodeURIComponent(routingKey)}`,
        ));
    this.open = options.open ?? ((url) => new WebSocket(url) as unknown as SpacePushSocket);
    this.routingKeyOf = options.routingKeyOf ?? spaceRoutingKey;
  }

  /**
   * Subscribes a frame to a space's updates. Returns null when the space has no owner key yet, so
   * the frame polls as it did before push. `hidden` is whether the frame is off screen now.
   */
  subscribe(
    appId: string,
    options: { revisionId: string; hidden: boolean },
    listener: SpacePushSubscriber,
  ): SpacePushSubscription | null {
    const routingKey = this.routingKeyOf(appId);
    if (routingKey === undefined) return null;
    let channel = this.channels.get(appId);
    if (channel === undefined) {
      channel = {
        appId,
        routingKey,
        revisionId: options.revisionId,
        subscribers: new Set(),
        collections: new Map(),
        socket: null,
        subscribed: false,
        openedAt: null,
        live: false,
        failures: 0,
        parked: false,
        refused: this.refusedSpaces.has(appId),
        replacedRevision: null,
        movedRetry: false,
        retryTimer: null,
        heartbeatTimer: null,
        parkTimer: null,
      };
      this.channels.set(appId, channel);
    } else if (channel.routingKey !== routingKey) {
      // The owner moved: the frames keep their subscriptions and reconnect with the new key.
      this.rekey(channel, routingKey);
    }
    const current = channel;
    const subscriber: Subscriber = { listener, hidden: options.hidden };
    current.subscribers.add(subscriber);
    // A new revision asks the open socket for a fresh subscribe, so the server knows the revision.
    const revisionChanged = current.revisionId !== options.revisionId;
    current.revisionId = options.revisionId;
    if (revisionChanged && current.socket !== null && current.subscribed) {
      current.socket.send(this.subscribeMessage(current));
    }
    // A visible frame joining a parked space brings its socket back, whatever the park timer says.
    if (!options.hidden) this.unpark(current);
    this.evaluate(current);
    // A frame joining a live space starts live too, since no snapshot will come for it.
    if (current.live) listener.onLive(true);
    if (
      !current.refused &&
      !current.parked &&
      current.socket === null &&
      current.retryTimer === null
    ) {
      this.connect(current);
    }
    return {
      watchCollection: (collection, limit) => {
        // The stream covers the largest limit any watch asks for, so a smaller watch never resubscribes.
        const known = current.collections.get(collection);
        if (!current.subscribers.has(subscriber) || (known !== undefined && known >= limit)) {
          return;
        }
        current.collections.set(collection, limit);
        // An open socket takes the new set as a fresh subscribe; an unopened one sends it on open.
        if (current.socket !== null && current.subscribed) {
          current.socket.send(this.subscribeMessage(current));
        }
      },
      setHidden: (hidden) => {
        if (subscriber.hidden === hidden || !current.subscribers.has(subscriber)) return;
        subscriber.hidden = hidden;
        this.evaluate(current);
        if (!hidden && current.parked) this.unpark(current);
        // A page shown again retries a pending hidden-tab reconnect on the visible cadence.
        if (!hidden && !current.parked && current.retryTimer !== null) {
          clearTimeout(current.retryTimer);
          current.retryTimer = setTimeout(
            () => this.connect(current),
            nextReconnectDelay(Math.max(current.failures, 1), false, true),
          );
        }
      },
      release: () => {
        if (!current.subscribers.delete(subscriber)) return;
        if (current.subscribers.size === 0) {
          this.dispose(current);
          if (this.channels.get(appId) === current) this.channels.delete(appId);
          return;
        }
        this.evaluate(current);
      },
    };
  }

  private subscribeMessage(channel: Channel): string {
    const collections = Array.from(channel.collections, ([name, limit]) => ({ name, limit }));
    return JSON.stringify({
      type: "subscribe",
      revision_id: channel.revisionId,
      collections,
    });
  }

  private connect(channel: Channel): void {
    // A retry that fired is spent, even when it connects nothing: a later subscriber may connect.
    channel.retryTimer = null;
    if (channel.refused || channel.subscribers.size === 0) return;
    if (channel.replacedRevision === channel.revisionId) return;
    // A reconnect uses the owner key learned since the last socket, not the one it opened with.
    const learned = this.routingKeyOf(channel.appId);
    if (learned !== undefined) channel.routingKey = learned;
    let socket: SpacePushSocket;
    try {
      socket = this.open(this.url(channel.appId, channel.routingKey));
    } catch {
      this.scheduleRetry(channel);
      return;
    }
    channel.socket = socket;
    socket.onopen = () => {
      if (channel.socket !== socket) return;
      socket.send(this.subscribeMessage(channel));
      channel.subscribed = true;
      channel.openedAt = Date.now();
      this.armHeartbeat(channel, socket);
    };
    socket.onmessage = (event) => {
      if (channel.socket !== socket) return;
      this.armHeartbeat(channel, socket);
      this.receive(channel, event.data);
    };
    socket.onclose = (event) => {
      if (channel.socket !== socket) return;
      this.lose(channel, event.code, event.reason);
    };
    socket.onerror = () => {
      // A failure is followed by a close, which decides the retry.
    };
  }

  private receive(channel: Channel, data: unknown): void {
    const frame = parseSpacePushFrame(data);
    if (frame === null) return;
    if (frame.kind === "heartbeat") return;
    if (frame.kind === "snapshot") {
      channel.movedRetry = false;
      // The server took the channel's revision, so an earlier refusal no longer applies: a
      // rollback to the refused revision may reconnect.
      channel.replacedRevision = null;
      this.setLive(channel, true);
      this.deliver(channel, frame);
      return;
    }
    if (frame.kind === "changed") {
      this.deliver(channel, frame);
      return;
    }
    // Revoked: the viewer's access ended. The frames read so they see the real refusal, and push
    // stops for the page, so polling carries the space from here.
    this.deliver(channel, { kind: "resync" });
    this.end(channel, true);
  }

  private deliver(channel: Channel, frame: SpacePushFrame | { kind: "resync" }): void {
    for (const subscriber of Array.from(channel.subscribers)) {
      subscriber.listener.onFrame(frame);
    }
  }

  private setLive(channel: Channel, live: boolean): void {
    if (channel.live === live) return;
    channel.live = live;
    for (const subscriber of Array.from(channel.subscribers)) {
      subscriber.listener.onLive(live);
    }
  }

  private armHeartbeat(channel: Channel, socket: SpacePushSocket): void {
    if (channel.heartbeatTimer !== null) clearTimeout(channel.heartbeatTimer);
    channel.heartbeatTimer = setTimeout(() => {
      if (channel.socket !== socket) return;
      // A silent socket is dead: drop it and retry as after any loss.
      socket.onclose = null;
      socket.onmessage = null;
      socket.onopen = null;
      try {
        socket.close(4000);
      } catch {
        // Closing a dead socket may throw; the connection is abandoned either way.
      }
      this.lose(channel, 1006);
    }, HEARTBEAT_DEAD_MS);
  }

  /** The socket ended without the hub asking: retry, unless the code refuses push for good. */
  private lose(channel: Channel, code: number, reason?: string): void {
    // A connection that stayed up for a while counts as healthy, so its failures start the backoff over.
    if (channel.openedAt !== null && Date.now() - channel.openedAt >= HEALTHY_CONNECTION_MS) {
      channel.failures = 0;
    }
    channel.openedAt = null;
    channel.socket = null;
    channel.subscribed = false;
    if (channel.heartbeatTimer !== null) {
      clearTimeout(channel.heartbeatTimer);
      channel.heartbeatTimer = null;
    }
    if (code === SPACE_MOVED_CLOSE_CODE) noteRoutingKey(channel.appId, reason);
    this.setLive(channel, false);
    if (REFUSED_CLOSE_CODES.has(code)) {
      this.refuse(channel);
      return;
    }
    if (code === SPACE_REVISION_REPLACED_CLOSE_CODE) {
      // Retrying with the revision the close names would be refused again; a frame with the
      // published one reconnects (see connect). One may already have moved the channel past it,
      // while the close was on its way: then it reconnects now.
      channel.replacedRevision = reason || channel.revisionId;
      const movedOn = channel.replacedRevision !== channel.revisionId;
      if (movedOn && channel.subscribers.size > 0 && !channel.parked) {
        this.scheduleRetry(channel);
      }
      return;
    }
    if (channel.subscribers.size === 0 || channel.parked) return;
    // A moved space reconnects at once to its new process; a second failure backs off as any drop.
    if (code === SPACE_MOVED_CLOSE_CODE && !channel.movedRetry) {
      channel.movedRetry = true;
      channel.retryTimer = setTimeout(
        () => this.connect(channel),
        MOVED_RETRY_MIN_MS + Math.random() * MOVED_RETRY_JITTER_MS,
      );
      return;
    }
    this.scheduleRetry(channel);
  }

  private scheduleRetry(channel: Channel): void {
    channel.failures += 1;
    const visible = Array.from(channel.subscribers).some((subscriber) => !subscriber.hidden);
    if (channel.retryTimer !== null) clearTimeout(channel.retryTimer);
    channel.retryTimer = setTimeout(
      () => this.connect(channel),
      nextReconnectDelay(channel.failures, !visible, true),
    );
  }

  /** Parks or unparks the socket as the subscribers' visibility asks. */
  private evaluate(channel: Channel): void {
    const allHidden =
      channel.subscribers.size > 0 &&
      Array.from(channel.subscribers).every((subscriber) => subscriber.hidden);
    if (allHidden) {
      if (channel.parkTimer === null && !channel.parked) {
        channel.parkTimer = setTimeout(() => this.park(channel), PARK_AFTER_HIDDEN_MS);
      }
      return;
    }
    if (channel.parkTimer !== null) {
      clearTimeout(channel.parkTimer);
      channel.parkTimer = null;
    }
  }

  private park(channel: Channel): void {
    channel.parkTimer = null;
    if (channel.parked || channel.subscribers.size === 0) return;
    channel.parked = true;
    this.closeSocket(channel);
  }

  private unpark(channel: Channel): void {
    if (channel.parkTimer !== null) {
      clearTimeout(channel.parkTimer);
      channel.parkTimer = null;
    }
    if (!channel.parked) return;
    channel.parked = false;
    if (!channel.refused && channel.socket === null) this.connect(channel);
  }

  private closeSocket(channel: Channel): void {
    const socket = channel.socket;
    channel.socket = null;
    channel.subscribed = false;
    if (channel.heartbeatTimer !== null) {
      clearTimeout(channel.heartbeatTimer);
      channel.heartbeatTimer = null;
    }
    if (channel.retryTimer !== null) {
      clearTimeout(channel.retryTimer);
      channel.retryTimer = null;
    }
    if (socket !== null) {
      socket.onopen = null;
      socket.onmessage = null;
      socket.onclose = null;
      socket.onerror = null;
      try {
        socket.close(1000);
      } catch {
        // A socket that is already gone needs no close.
      }
    }
    this.setLive(channel, false);
  }

  /** Ends push for a space: its socket closes and nothing reconnects it until the page reloads. */
  private end(channel: Channel, refuse: boolean): void {
    if (refuse) this.refuse(channel);
    this.closeSocket(channel);
  }

  private refuse(channel: Channel): void {
    channel.refused = true;
    this.refusedSpaces.add(channel.appId);
  }

  /** Moves a space's subscribers to a new owner key: the old socket closes and a new one opens. */
  private rekey(channel: Channel, routingKey: string): void {
    this.closeSocket(channel);
    channel.routingKey = routingKey;
    channel.failures = 0;
    channel.movedRetry = false;
    channel.refused = this.refusedSpaces.has(channel.appId);
  }

  private dispose(channel: Channel): void {
    if (channel.parkTimer !== null) clearTimeout(channel.parkTimer);
    channel.parkTimer = null;
    this.closeSocket(channel);
    channel.subscribers.clear();
  }
}

/** The page's hub: every frame of the tab shares it. */
export const spacePushHub = new SpacePushHub();

/**
 * Subscribes a frame to its space's push updates, or returns null when push cannot run for it.
 * The frame's bridge receives the frames through `listener`.
 */
export function subscribeSpacePush(
  appId: string,
  options: { revisionId: string; hidden: boolean },
  listener: SpacePushSubscriber,
): SpacePushSubscription | null {
  return spacePushHub.subscribe(appId, options, listener);
}
