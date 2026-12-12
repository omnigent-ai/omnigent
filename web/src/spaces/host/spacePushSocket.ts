// The space update stream: one WebSocket per space per tab, shared by the frames that show the
// space (`WS /v1/spaces/{app_id}/updates`, owner-keyed). The owner replica pushes which
// collections changed and at which versions; it never sends values. The host holds the socket,
// since a sandboxed frame cannot open one, and hands each frame what it needs through its bridge.
//
// Lifecycle: a socket opens when the first frame subscribes and closes when the last one leaves.
// It reconnects with jittered backoff and resubscribes from the last cursor. A missing heartbeat
// for HEARTBEAT_DEAD_MS counts as dead. While every subscriber is hidden, the socket closes after
// PARK_AFTER_HIDDEN_MS and reopens from its cursor when one shows again. Close codes 4404 (feature
// off or space unknown) and 4403 (permission denied), and a `revoked` frame, end push for the
// page: those spaces are read by polling, and a refused space is not retried until reload.

import { resolveWebSocketUrl } from "@/lib/host";
import { nextReconnectDelay } from "@/lib/reconnectBackoff";

import { spaceRoutingKey } from "../api/spaceApi";

/** One collection entry a push frame names: a record's ID, version, and whether it was deleted. */
export interface SpacePushEntry {
  id: string;
  version: string;
  deleted: boolean;
}

/** The changed collections of a push frame, each with the entries that changed in it. */
export type SpacePushChanges = Record<string, SpacePushEntry[]>;

export type SpacePushFrame =
  | { kind: "snapshot"; cursor: string; resync: boolean; changed: SpacePushChanges }
  | { kind: "changed"; scope: "shared" | "viewer"; cursor: string; changed: SpacePushChanges }
  | { kind: "revoked" }
  | { kind: "heartbeat" };

/** The socket surface the hub uses; a browser WebSocket satisfies it. */
export interface SpacePushSocket {
  onopen: ((event: unknown) => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
  onclose: ((event: { code: number }) => void) | null;
  onerror: ((event: unknown) => void) | null;
  send: (data: string) => void;
  close: (code?: number) => void;
}

export interface SpacePushSubscriber {
  /** A frame the server pushed, or a reconnect's resync (`resync` true, nothing changed). */
  onFrame: (frame: SpacePushFrame | { kind: "resync" }) => void;
  /** Whether push is live for the space: true once its first snapshot arrives, false once it ends. */
  onLive: (live: boolean) => void;
}

export interface SpacePushSubscription {
  setHidden: (hidden: boolean) => void;
  release: () => void;
}

export const HEARTBEAT_DEAD_MS = 75_000;
export const PARK_AFTER_HIDDEN_MS = 5 * 60_000;
/** The server closes a socket with 4409 when the space moved to another server process. */
export const SPACE_MOVED_CLOSE_CODE = 4409;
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
      const changed = parseChanges(value.changed);
      if (changed === null || typeof value.cursor !== "string") return null;
      return { kind: "snapshot", cursor: value.cursor, resync: value.resync === true, changed };
    }
    case "changed": {
      const changed = parseChanges(value.changed);
      if (changed === null || typeof value.cursor !== "string") return null;
      return {
        kind: "changed",
        scope: value.scope === "viewer" ? "viewer" : "shared",
        cursor: value.cursor,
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
  readonly routingKey: string;
  revisionId: string;
  readonly subscribers: Set<Subscriber>;
  socket: SpacePushSocket | null;
  cursor: string | null;
  live: boolean;
  /** Whether the socket has been live at least once: a later snapshot is a reconnect, which resyncs. */
  everLive: boolean;
  failures: number;
  parked: boolean;
  /** Set for a refused space: no socket is opened again until the page reloads. */
  refused: boolean;
  /** Set while the one prompt reconnect after a move is pending or in progress. */
  movedRetry: boolean;
  retryTimer: ReturnType<typeof setTimeout> | null;
  heartbeatTimer: ReturnType<typeof setTimeout> | null;
  parkTimer: ReturnType<typeof setTimeout> | null;
}

/** Holds the space update sockets of one page. */
export class SpacePushHub {
  private readonly channels = new Map<string, Channel>();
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
    if (channel === undefined || channel.routingKey !== routingKey) {
      if (channel !== undefined) this.dispose(channel);
      channel = {
        appId,
        routingKey,
        revisionId: options.revisionId,
        subscribers: new Set(),
        socket: null,
        cursor: null,
        live: false,
        everLive: false,
        failures: 0,
        parked: false,
        refused: false,
        movedRetry: false,
        retryTimer: null,
        heartbeatTimer: null,
        parkTimer: null,
      };
      this.channels.set(appId, channel);
    }
    const subscriber: Subscriber = { listener, hidden: options.hidden };
    channel.subscribers.add(subscriber);
    channel.revisionId = options.revisionId;
    if (channel.parkTimer !== null && !options.hidden) this.unpark(channel);
    this.evaluate(channel);
    // A frame joining a live space starts live too, since no snapshot will come for it.
    if (channel.live) listener.onLive(true);
    if (
      !channel.refused &&
      !channel.parked &&
      channel.socket === null &&
      channel.retryTimer === null
    ) {
      this.connect(channel);
    }
    return {
      setHidden: (hidden) => {
        if (subscriber.hidden === hidden || !channel || !channel.subscribers.has(subscriber))
          return;
        subscriber.hidden = hidden;
        this.evaluate(channel);
        if (!hidden && channel.parked) this.unpark(channel);
      },
      release: () => {
        if (!channel.subscribers.delete(subscriber)) return;
        if (channel.subscribers.size === 0) {
          this.dispose(channel);
          if (this.channels.get(appId) === channel) this.channels.delete(appId);
          return;
        }
        this.evaluate(channel);
      },
    };
  }

  private connect(channel: Channel): void {
    if (channel.refused || channel.subscribers.size === 0) return;
    channel.retryTimer = null;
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
      socket.send(
        JSON.stringify({
          type: "subscribe",
          revision_id: channel.revisionId,
          since: channel.cursor,
        }),
      );
      this.armHeartbeat(channel, socket);
    };
    socket.onmessage = (event) => {
      if (channel.socket !== socket) return;
      this.armHeartbeat(channel, socket);
      this.receive(channel, event.data);
    };
    socket.onclose = (event) => {
      if (channel.socket !== socket) return;
      this.lose(channel, event.code);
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
      channel.cursor = frame.cursor;
      channel.failures = 0;
      channel.movedRetry = false;
      const reconnect = channel.everLive;
      this.setLive(channel, true);
      this.deliver(channel, {
        kind: "snapshot",
        cursor: frame.cursor,
        // A reconnect reads everything at once, the reconciliation a dropped stream needs.
        resync: frame.resync || reconnect,
        changed: frame.changed,
      });
      return;
    }
    if (frame.kind === "changed") {
      channel.cursor = frame.cursor;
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
    if (live) channel.everLive = true;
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
  private lose(channel: Channel, code: number): void {
    channel.socket = null;
    if (channel.heartbeatTimer !== null) {
      clearTimeout(channel.heartbeatTimer);
      channel.heartbeatTimer = null;
    }
    this.setLive(channel, false);
    if (REFUSED_CLOSE_CODES.has(code)) {
      channel.refused = true;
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
      nextReconnectDelay(channel.failures, !visible),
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
    channel.refused = channel.refused || refuse;
    this.closeSocket(channel);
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
